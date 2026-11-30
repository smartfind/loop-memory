"""DNS-rebinding guard — a website must not be able to drive the local API.

Audit 2026-11-30 (loop-memory 0.4.24).

The CSRF guard in ``loop_memory/serve/app.py`` compares the ``Origin``
header with the ``Host`` header. Both are supplied by the client, so a
remote website can make them agree: point an attacker-owned domain at
``127.0.0.1`` (DNS rebinding) and the browser sends

    Host: evil.example.com:7767
    Origin: http://evil.example.com:7767

which the CSRF guard reads as a same-origin request. The read leg is
the damaging one — the CSRF guard only ever ran on state-changing
methods, and ``GET /api/memories`` is a **public** path, so a rebound
``GET`` exfiltrated the whole store even with an auth token configured.

The fix is a host allow-list: a request is answered only when its
``Host`` names this machine.

Upstream pattern reference (no code copied):
``EverMind-AI/EverOS`` v1.8.0 (2026-11-25) — "Every route now refuses
a request that carries another site's ``Origin`` **or arrives under a
public domain name**".
"""

from __future__ import annotations

import socket
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from loop_memory.doctor import run_checks
from loop_memory.security.hostguard import (
    host_is_allowed,
    looks_like_browser_fetch,
    machine_host_names,
    split_host_port,
)
from loop_memory.serve.app import create_app
from loop_memory.storage.sqlite_store import MemoryStore

TERM = "dnsrebind"


class HostHeaderParsingTests(unittest.TestCase):
    """The Host header comes in three shapes; all of them are parsed."""

    def test_a_host_with_a_port_is_split(self) -> None:
        self.assertEqual(split_host_port("example.com:7767"), ("example.com", "7767"))

    def test_a_host_without_a_port_is_kept_whole(self) -> None:
        self.assertEqual(split_host_port("example.com"), ("example.com", None))

    def test_a_bracketed_ipv6_literal_is_split(self) -> None:
        self.assertEqual(split_host_port("[::1]:7767"), ("::1", "7767"))

    def test_a_bare_ipv6_literal_is_not_mistaken_for_a_port(self) -> None:
        self.assertEqual(split_host_port("::1"), ("::1", None))

    def test_the_hostname_is_lower_cased(self) -> None:
        self.assertEqual(split_host_port("EXAMPLE.com:80")[0], "example.com")

    def test_an_empty_header_yields_nothing(self) -> None:
        self.assertEqual(split_host_port(""), ("", None))


class HostGuardPolicyTests(unittest.TestCase):
    """The allow-list policy itself."""

    def test_loopback_addresses_are_allowed(self) -> None:
        for host in ("127.0.0.1:7767", "127.0.0.2:7767", "[::1]:7767"):
            allowed, _reason = host_is_allowed(host)
            self.assertTrue(allowed, f"{host} must be allowed")

    def test_localhost_and_rfc6761_names_are_allowed(self) -> None:
        for host in ("localhost:7767", "app.localhost:7767"):
            allowed, _reason = host_is_allowed(host)
            self.assertTrue(allowed, f"{host} must be allowed")

    def test_a_public_domain_name_is_refused(self) -> None:
        allowed, reason = host_is_allowed("evil.example.com:7767")
        self.assertFalse(allowed)
        self.assertIn("public domain name", reason)

    def test_this_machine_s_own_name_is_allowed(self) -> None:
        own = socket.gethostname().lower()
        if "." in own:  # a bare label is covered by the single-label rule
            allowed, _reason = host_is_allowed(own)
            self.assertTrue(allowed, f"{own} must be allowed")

    def test_the_machine_names_contain_the_loopback_addresses(self) -> None:
        names = machine_host_names()
        self.assertIn("127.0.0.1", names)
        self.assertIn("localhost", names)

    def test_a_missing_host_header_is_allowed(self) -> None:
        allowed, reason = host_is_allowed("")
        self.assertTrue(allowed)
        self.assertIn("no Host", reason)

    def test_an_explicitly_allowed_host_is_allowed(self) -> None:
        allowed, reason = host_is_allowed(
            "proxy.example.com:7767", ["proxy.example.com"],
        )
        self.assertTrue(allowed)
        self.assertIn("explicitly", reason)

    def test_an_explicitly_allowed_host_ignores_its_port(self) -> None:
        allowed, _reason = host_is_allowed("proxy.example.com:9999", ["proxy.example.com"])
        self.assertTrue(allowed)

    def test_a_single_label_host_is_refused_for_a_browser(self) -> None:
        allowed, reason = host_is_allowed("evil", browser_request=True)
        self.assertFalse(allowed)
        self.assertIn("browser", reason)

    def test_a_single_label_host_is_allowed_for_a_plain_client(self) -> None:
        # A single-label name cannot be registered in public DNS, so a
        # remote site cannot point it at 127.0.0.1.
        allowed, _reason = host_is_allowed("testserver")
        self.assertTrue(allowed)

    def test_an_address_that_is_not_this_machine_is_refused(self) -> None:
        allowed, reason = host_is_allowed("203.0.113.7:7767")
        self.assertFalse(allowed)
        self.assertIn("not this machine", reason)


class BrowserFetchDetectionTests(unittest.TestCase):
    """The browser / command-line discriminator."""

    def test_sec_fetch_headers_mean_a_browser(self) -> None:
        headers = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}
        self.assertTrue(looks_like_browser_fetch(headers))

    def test_a_plain_client_has_none_of_them(self) -> None:
        self.assertFalse(looks_like_browser_fetch({"User-Agent": "curl/8.0"}))

    def test_an_empty_header_set_is_not_a_browser(self) -> None:
        self.assertFalse(looks_like_browser_fetch({}))


class RebindingRouteTests(unittest.TestCase):
    """The guard as the HTTP surface actually behaves."""

    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="lm_rebind_")
        self.store = MemoryStore(Path(tmp) / "t.db")
        self.client = TestClient(create_app(self.store))

    # -- the attack ------------------------------------------------------

    def test_a_rebound_write_is_refused_and_never_lands(self) -> None:
        r = self.client.post(
            "/api/v1/memories",
            headers={
                "Host": "evil.example.com:7767",
                "Origin": "http://evil.example.com:7767",
            },
            json={"text": f"{TERM} rebound write", "kind": "fact"},
        )
        self.assertEqual(r.status_code, 403)
        self.assertIn("Host not allowed", r.json()["error"])
        self.assertEqual(
            [m.text for m in self.store.list_memories(limit=50) if TERM in (m.text or "")],
            [],
            "a refused request must not write to the store",
        )

    def test_a_rebound_read_of_a_public_path_is_refused(self) -> None:
        # GET /api/memories is a *public* path: no bearer token is
        # required, so before the fix this handed the whole store to
        # the attacker's page.
        self.store.upsert_memory(kind="fact", text=f"{TERM} private note")
        r = self.client.get("/api/memories", headers={"Host": "evil.example.com:7767"})
        self.assertEqual(r.status_code, 403)
        self.assertNotIn(TERM, r.text)

    def test_a_rebound_read_of_a_probe_path_is_refused(self) -> None:
        r = self.client.get("/api/healthz", headers={"Host": "evil.example.com:7767"})
        self.assertEqual(r.status_code, 403)

    def test_a_rebound_read_of_a_protected_path_is_refused(self) -> None:
        r = self.client.get("/api/v1/memories", headers={"Host": "evil.example.com:7767"})
        self.assertEqual(r.status_code, 403)

    def test_a_rebound_request_with_browser_headers_is_refused(self) -> None:
        # A single-label host is refused outright when it arrives from
        # a browser (the Sec-Fetch-* headers every browser sends).
        r = self.client.get(
            "/api/healthz",
            headers={"Host": "evil", "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(r.status_code, 403)

    def test_the_refusal_carries_the_security_headers(self) -> None:
        r = self.client.get("/api/healthz", headers={"Host": "evil.example.com:7767"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertTrue(r.headers.get("Content-Security-Policy"))

    # -- the traffic that must keep working -----------------------------

    def test_local_traffic_is_unaffected(self) -> None:
        for host in ("127.0.0.1:7767", "localhost:7767", "[::1]:7767", "testserver"):
            r = self.client.get("/api/healthz", headers={"Host": host})
            self.assertEqual(r.status_code, 200, f"{host} must still be served")

    def test_a_normal_write_still_works(self) -> None:
        r = self.client.post(
            "/api/v1/memories",
            headers={"Host": "127.0.0.1:7767"},
            json={"text": f"{TERM} honest write", "kind": "fact"},
        )
        self.assertEqual(r.status_code, 200)

    def test_the_csrf_guard_still_refuses_a_cross_origin_post(self) -> None:
        # The host guard does not replace the CSRF guard: a local Host
        # with a foreign Origin is still refused.
        r = self.client.post(
            "/api/admin/auth/token",
            headers={"Host": "127.0.0.1:7767", "Origin": "https://attacker.example"},
        )
        self.assertEqual(r.status_code, 403)
        self.assertIn("Cross-origin", r.json()["error"])

    # -- the operator escape hatch ---------------------------------------

    def test_an_operator_allowed_host_is_served(self) -> None:
        self.store.set_setting("loop_memory_allowed_hosts", ["proxy.example.com"])
        r = self.client.get("/api/healthz", headers={"Host": "proxy.example.com:7767"})
        self.assertEqual(r.status_code, 200)

    def test_the_admin_endpoint_sets_and_clears_the_allow_list(self) -> None:
        r = self.client.get("/api/admin/allowed-hosts")
        self.assertEqual(r.status_code, 200)
        self.assertIn("machine_hosts", r.json())

        r = self.client.put(
            "/api/admin/allowed-hosts",
            json={"allowed_hosts": ["Proxy.Example.com:443"]},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["allowed_hosts"], ["proxy.example.com"])

        r = self.client.get("/api/healthz", headers={"Host": "proxy.example.com:7767"})
        self.assertEqual(r.status_code, 200)

        r = self.client.delete("/api/admin/allowed-hosts")
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/api/healthz", headers={"Host": "proxy.example.com:7767"})
        self.assertEqual(r.status_code, 403)


class HostGuardDoctorTests(unittest.TestCase):
    """``loop-memory doctor`` reports the guard."""

    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="lm_rebind_doc_")
        self.store = MemoryStore(Path(tmp) / "t.db")

    def _check(self, name: str):
        for c in run_checks(self.store):
            if c.name == name:
                return c
        self.fail(f"doctor has no {name} check")

    def test_the_guard_is_reported_as_ok_by_default(self) -> None:
        check = self._check("host_guard")
        self.assertEqual(check.status, "ok")

    def test_an_extra_allowed_host_is_reported(self) -> None:
        self.store.set_setting("loop_memory_allowed_hosts", ["proxy.example.com"])
        check = self._check("host_guard")
        self.assertEqual(check.status, "info")
        self.assertIn("proxy.example.com", check.message)


if __name__ == "__main__":
    unittest.main()
