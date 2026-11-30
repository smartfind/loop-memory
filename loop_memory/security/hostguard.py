"""Host-header allow-list — the DNS-rebinding guard for the local API.

Audit 2026-11-30 (loop-memory 0.4.24).

Background
----------
The local API already had a CSRF guard: a state-changing request must
carry an ``Origin`` that matches its ``Host``. That guard compares two
headers that **the client supplies**. A remote website can supply both
of them.

The attack it did not stop is **DNS rebinding**:

1. The attacker owns ``evil.example.com`` and serves it with a DNS
   record pointing at ``127.0.0.1`` and a very short TTL.
2. The user visits ``http://evil.example.com:7767/`` in a browser that
   caches the first (public) answer for a moment.
3. The browser now treats ``evil.example.com:7767`` as the origin of
   the page, and fetches the API from the victim's own machine. Every
   request carries ``Host: evil.example.com:7767`` and
   ``Origin: http://evil.example.com:7767`` — **the two headers
   agree**, so the CSRF guard sees "same origin" and lets it through.
4. The page reads the victim's whole memory database and writes
   arbitrary memories into it.

The read leg is the worst part: the CSRF guard only ever ran on
``POST`` / ``PUT`` / ``DELETE`` / ``PATCH``, and ``GET /api/memories``
and ``GET /api/recall`` are **public** paths (no bearer token
required), so a rebound ``GET`` exfiltrated the store even on a
server where the operator had configured a token.

Upstream pattern reference (no code copied):
``EverMind-AI/EverOS`` v1.8.0 (2026-11-25) closed the same class of
hole the same week: "Every route now refuses a request that carries
another site's ``Origin`` **or arrives under a public domain name**".
Loop Memory already had the first half; this module is the second.

What this module does
---------------------
:func:`host_is_allowed` decides whether a ``Host`` header names *this
machine*. A request that names something else is refused before it
reaches any route, so no page, probe or API call can be driven by a
remote site.

The policy, in order:

1. **No ``Host`` header at all** — allowed. A browser always sends
   one, so this cannot be a rebind; it is an HTTP/1.0 client.
2. **An operator-configured name** (``loop_memory_allowed_hosts``) —
   allowed. This is the escape hatch for a reverse proxy that
   forwards its own domain.
3. **``localhost`` and ``*.localhost``** — allowed (RFC 6761).
4. **An IP literal this machine owns** — loopback (``127.0.0.0/8``,
   ``::1``), the unspecified bind address (``0.0.0.0`` / ``::``), or
   one of this machine's own addresses — allowed.
5. **A name this machine owns** — its hostname, the short form of it,
   or its FQDN — allowed.
6. **Any other name** — refused. A dotted name is a *public domain
   name* and is the DNS-rebinding vector; a single-label name cannot
   be registered in public DNS, so it is only accepted from a client
   that is not a browser (see :func:`looks_like_browser_fetch`).

Residual risk (documented in ``SECURITY.md``): a single-label name
that a **local** mDNS responder answers with ``127.0.0.1`` is refused
when it arrives from a browser (rule 6 plus the browser check), but it
is accepted from a plain command-line client. Closing that last gap
needs a DNS-level control, not a header check.
"""

from __future__ import annotations

import ipaddress
import socket
import time
from typing import Iterable

__all__ = [
    "BROWSER_FETCH_HEADERS",
    "host_is_allowed",
    "looks_like_browser_fetch",
    "machine_host_names",
    "split_host_port",
]

#: The ``Sec-Fetch-*`` headers every modern browser attaches to every
#: request. Their presence is what tells a rebound request apart from
#: a plain command-line client.
BROWSER_FETCH_HEADERS = (
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "sec-fetch-user",
)

#: How long the machine's own names stay cached. A DHCP lease or a
#: renamed host changes the answer, but not within a minute.
_NAMES_TTL_SECONDS = 60.0

_names_cache: dict[str, tuple[float, frozenset[str]]] = {}


def split_host_port(host_header: str) -> tuple[str, str | None]:
    """Split a ``Host`` header into ``(hostname, port)``.

    Handles the three shapes a ``Host`` header can take:

    * ``example.com`` -> ``("example.com", None)``
    * ``example.com:7767`` -> ``("example.com", "7767")``
    * ``[::1]:7767`` -> ``("::1", "7767")`` (IPv6 literals are
      bracketed in a ``Host`` header)

    A bare IPv6 literal without brackets (``::1``) is returned whole.
    The hostname is lower-cased; the port is returned as a string or
    ``None``.
    """
    raw = (host_header or "").strip()
    if not raw:
        return "", None
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return raw.lower(), None
        host = raw[1:end]
        rest = raw[end + 1:]
        port = rest[1:] if rest.startswith(":") else None
        return host.lower(), (port or None)
    if raw.count(":") == 1:
        host, _, port = raw.partition(":")
        return host.lower(), (port or None)
    # No port (a bare hostname) or a bare IPv6 literal.
    return raw.lower(), None


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _collect_machine_names() -> set[str]:
    """Every host name and IP address that belongs to this machine."""
    names: set[str] = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "::"}

    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = ""
    if hostname:
        hostname = hostname.strip().lower()
        names.add(hostname)
        short = hostname.split(".")[0]
        if short:
            names.add(short)

    try:
        fqdn = socket.getfqdn()
    except (OSError, UnicodeError):
        fqdn = ""
    if fqdn:
        names.add(fqdn.strip().lower())
        short = fqdn.strip().lower().split(".")[0]
        if short:
            names.add(short)

    # Every address this machine answers on. The hostname lookup finds
    # the LAN address; the empty lookup finds every local interface.
    for probe in (hostname or None, None):
        try:
            infos = socket.getaddrinfo(probe, None)
        except (OSError, UnicodeError):
            continue
        for info in infos:
            try:
                addr = info[4][0]
            except (IndexError, TypeError):
                continue
            if addr:
                names.add(str(addr).lower())

    return names


def machine_host_names(*, ttl: float = _NAMES_TTL_SECONDS) -> frozenset[str]:
    """The host names and IP addresses this machine owns.

    Cached for :data:`_NAMES_TTL_SECONDS` so the request path does not
    pay for a DNS lookup on every call.
    """
    now = time.monotonic()
    hit = _names_cache.get("names")
    if hit is not None and (now - hit[0]) < ttl:
        return hit[1]
    names = frozenset(_collect_machine_names())
    _names_cache["names"] = (now, names)
    return names


def looks_like_browser_fetch(headers) -> bool:
    """True when the request carries browser ``Sec-Fetch-*`` headers.

    Every modern browser attaches them to every request, including a
    rebound one. A command-line client (``curl``, the SDK, the
    watcher) attaches none, so their absence is what tells the two
    apart.
    """
    try:
        present = {str(k).lower() for k in headers.keys()}
    except AttributeError:
        return False
    return any(name in present for name in BROWSER_FETCH_HEADERS)


def host_is_allowed(
    host_header: str,
    extra_names: Iterable[str] = (),
    *,
    browser_request: bool = False,
) -> tuple[bool, str]:
    """Decide whether a ``Host`` header names this machine.

    Returns ``(allowed, reason)``. The reason is meant for the server
    log and for the operator — it is not a secret and it tells an
    attacker nothing they cannot already see.
    """
    host, _port = split_host_port(host_header)
    if not host:
        # No Host header: an HTTP/1.0 client or a raw socket. A
        # browser always sends one, so this is never a rebind.
        return True, "no Host header"

    allowed_extra = {
        str(name).strip().lower()
        for name in (extra_names or ())
        if str(name).strip()
    }
    if host in allowed_extra:
        return True, "the operator allowed this host explicitly"

    if host == "localhost" or host.endswith(".localhost"):
        return True, "an RFC 6761 local name"

    names = machine_host_names()

    if _is_ip_literal(host):
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None:
            if ip.is_loopback:
                return True, "a loopback address"
            if ip.is_unspecified:
                return True, "the unspecified bind address"
            if host in names:
                return True, "an address of this machine"
        return False, "an address that is not this machine"

    if host in names:
        return True, "a name of this machine"

    if "." not in host:
        # A single-label name cannot be registered in public DNS, so a
        # remote site cannot point it at 127.0.0.1. It is still
        # refused when it arrives from a browser, because that is the
        # shape of a rebind.
        if browser_request:
            return False, "a browser request for a host this machine does not own"
        return True, "a local single-label name from a non-browser client"

    return False, "a public domain name that is not this machine"
