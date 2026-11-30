"""One namespace rule on every surface — write it and address it the same way.

Audit 2026-11-30 (loop-memory 0.4.24).

The escape hatch the README documents -- "pass ``agent_id=""`` to write
into the global namespace" -- only worked on *some* surfaces, and the
surfaces disagreed with each other:

* the SDK store client, the SDK HTTP client and the REST route stored
  the literal empty string as a namespace name, so the row landed in a
  namespace nobody could address: another agent asking for its own
  namespace never saw it, and the writer itself could not find it
  again by ``external_id``. It was a dead letter box.
* the MCP ``remember`` tool read ``arguments.get("agent_id") or ctx``,
  so an explicit empty string fell back to the *session's* private
  namespace instead of the global one -- the caller asked for a
  shared memory and got a private one.
* every **read** path already treated a falsy namespace as "no
  restriction", i.e. the global namespace.

So "write to the global namespace" meant three different things on
three different surfaces, and the only reliable way to lose a memory
was to write it with the documented escape hatch.

A second, quieter defect: the global namespace could not be addressed
by ``external_id`` at all. ``find_memory_by_external_id`` bailed out on
a falsy ``agent_id`` and then compared with ``=``, and ``agent_id IS
NULL`` is not ``agent_id = ''`` -- so ``forget(external_id=...)`` on a
global row silently reported "deleted=0" and ``feedback()`` silently
did nothing. An external system that pushed a memory could never
update or delete its own row.

This release makes the rule identical everywhere:

* the argument is **absent** -- the surface falls back to its own
  session identity (the SDK's ``agent_id=`` default, the MCP server's
  ``LOOP_MEMORY_AGENT_ID``);
* the argument is **explicitly empty** (``""`` or whitespace) -- the
  global namespace, on every surface;
* ``None`` and ``""`` address the same namespace in the store, and
  ``external_id`` can address a global row on every surface.

Upstream pattern references (no code copied):

* ``thedotmack/claude-mem`` v15.19.0 (#6105) -- "one operation must
  enforce one rule on every surface".
* ``rohitg00/agentmemory`` v0.9.34 (#1846) -- "memories saved through
  a bridge that has its own ``AGENT_ID`` carry that agent": the
  identity the caller asked for is the identity the write carries.
* ``CaviraOSS/LongMemory`` v2.0.1 (#181) -- scope MCP tool calls to
  the authenticated tenant.
"""

from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from loop_memory.serve.app import create_app
from loop_memory.sdk import MemoryClient
from loop_memory.storage.sqlite_store import MemoryStore

try:  # pre-0.4.24 stores have no namespace normaliser at all
    from loop_memory.storage.sqlite_store import _normalise_namespace
except ImportError:  # pragma: no cover - exercised against old code
    _normalise_namespace = None

TERM = "quixotic"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Server:
    """A real loopback HTTP server, so the SDK's urllib-based HTTP
    client is exercised end to end (not through a stub transport)."""

    def __init__(self, store: MemoryStore) -> None:
        import uvicorn

        self.port = _free_port()
        config = uvicorn.Config(
            create_app(store, static_dir=None),
            host="127.0.0.1",
            port=self.port,
            log_level="error",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.time() + 20.0
        while time.time() < deadline:
            if getattr(self._server, "started", False):
                return
            time.sleep(0.02)
        raise RuntimeError("uvicorn did not start in time")

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


class StoreNamespaceTests(unittest.TestCase):
    """The store is where the rule has to be true for every caller."""

    def setUp(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="loop_ns_store_"))
        self.store = MemoryStore(tmp / "ns.db")

    def test_none_and_empty_string_are_the_same_namespace(self) -> None:
        if _normalise_namespace is None:
            self.fail("the store does not normalise namespaces at all")
        self.assertIsNone(_normalise_namespace(None))
        self.assertIsNone(_normalise_namespace(""))
        self.assertIsNone(_normalise_namespace("   "))
        self.assertEqual(_normalise_namespace(" agent-a "), "agent-a")

    def test_an_empty_agent_id_writes_into_the_global_namespace(self) -> None:
        self.store.upsert_memory(
            kind="fact", text=f"{TERM} global", agent_id="", external_id="g1",
        )
        row = self.store.list_memories(agent_id="", external_id="g1")
        self.assertEqual(len(row), 1)
        self.assertIsNone(row[0].agent_id)

    def test_a_whitespace_agent_id_writes_into_the_global_namespace(self) -> None:
        self.store.upsert_memory(
            kind="fact", text=f"{TERM} blank", agent_id="   ", external_id="g2",
        )
        row = self.store.list_memories(agent_id="", external_id="g2")
        self.assertEqual(len(row), 1)
        self.assertIsNone(row[0].agent_id)

    def test_a_global_row_is_found_by_external_id(self) -> None:
        self.store.upsert_memory(
            kind="fact", text=f"{TERM} global", agent_id="", external_id="g3",
        )
        found = self.store.find_memory_by_external_id(None, "g3")
        self.assertIsNotNone(found)
        found = self.store.find_memory_by_external_id("", "g3")
        self.assertIsNotNone(found)

    def test_a_global_row_is_not_found_under_another_namespace(self) -> None:
        self.store.upsert_memory(
            kind="fact", text=f"{TERM} global", agent_id="", external_id="g4",
        )
        self.assertIsNone(self.store.find_memory_by_external_id("agent-b", "g4"))

    def test_a_namespaced_row_is_still_found_under_its_own_namespace(self) -> None:
        self.store.upsert_memory(
            kind="fact", text=f"{TERM} scoped", agent_id="agent-a",
            external_id="g5",
        )
        found = self.store.find_memory_by_external_id("agent-a", "g5")
        self.assertIsNotNone(found)
        self.assertEqual(found.agent_id, "agent-a")

    def test_a_legacy_empty_string_row_is_still_addressable(self) -> None:
        """A row written before 0.4.24 by a caller that used the
        documented empty-string escape hatch carries a literal ``''``.
        It belongs to the global namespace, so it must stay reachable
        by ``external_id`` and by an exact namespace filter -- the old
        behaviour turned it into a dead letter box."""
        row = self.store.upsert_memory(
            kind="fact", text=f"{TERM} legacy", agent_id="", external_id="legacy-1",
        )
        with self.store._conn() as c:
            c.execute(
                "UPDATE memories SET agent_id = '' WHERE id = ?", (row.id,),
            )
        found = self.store.find_memory_by_external_id(None, "legacy-1")
        self.assertIsNotNone(found)
        self.assertEqual(found.id, row.id)
        found = self.store.find_memory_by_external_id("", "legacy-1")
        self.assertIsNotNone(found)
        rows = self.store.list_memories(agent_id="", external_id="legacy-1")
        self.assertEqual([r.id for r in rows], [row.id])

    def test_a_scoped_row_is_not_reachable_from_the_global_namespace(self) -> None:
        self.store.upsert_memory(
            kind="fact", text=f"{TERM} scoped", agent_id="agent-a",
            external_id="g7",
        )
        self.assertIsNone(self.store.find_memory_by_external_id(None, "g7"))
        rows = self.store.list_memories(agent_id="", external_id="g7")
        self.assertEqual(rows, [])

    def test_a_re_push_into_the_global_namespace_updates_in_place(self) -> None:
        first = self.store.upsert_memory(
            kind="fact", text=f"{TERM} v1", agent_id="", external_id="g6",
        )
        second = self.store.upsert_memory(
            kind="fact", text=f"{TERM} v2", agent_id="", external_id="g6",
        )
        self.assertEqual(first.id, second.id)
        rows = self.store.list_memories(agent_id="", external_id="g6")
        self.assertEqual(len(rows), 1)


class InProcessSdkTests(unittest.TestCase):
    """The SDK's in-process store client."""

    def setUp(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="loop_ns_sdk_"))
        self.store = MemoryStore(tmp / "sdk.db")
        self.client = MemoryClient.memory(self.store)

    def test_an_empty_agent_id_writes_into_the_global_namespace(self) -> None:
        self.client.remember(
            f"{TERM} global", agent_id="", external_id="sdk-g1",
        )
        rows = self.store.list_memories(agent_id="", external_id="sdk-g1")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].agent_id)

    def test_a_global_row_can_be_forgotten_by_external_id(self) -> None:
        self.client.remember(f"{TERM} global", agent_id="", external_id="sdk-g2")
        deleted = self.client.forget(external_id="sdk-g2", agent_id="")
        self.assertEqual(deleted, 1)

    def test_a_global_row_can_take_feedback_by_external_id(self) -> None:
        self.client.remember(f"{TERM} global", agent_id="", external_id="sdk-g3")
        self.assertTrue(
            self.client.feedback(external_id="sdk-g3", value="up", agent_id="")
        )

    def test_the_default_namespace_is_used_when_the_argument_is_absent(self) -> None:
        client = MemoryClient.memory(self.store, agent_id="agent-a")
        client.remember(f"{TERM} scoped", external_id="sdk-g4")
        rows = self.store.list_memories(agent_id="agent-a", external_id="sdk-g4")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].agent_id, "agent-a")

    def test_another_namespace_cannot_see_a_scoped_row(self) -> None:
        client = MemoryClient.memory(self.store, agent_id="agent-a")
        client.remember(f"{TERM} scoped", external_id="sdk-g5")
        hits = client.recall(TERM, agent_id="agent-b")
        self.assertEqual([h for h in hits.memories if h.external_id == "sdk-g5"], [])


class HttpSdkTests(unittest.TestCase):
    """The SDK's HTTP client, against a real loopback server."""

    @classmethod
    def setUpClass(cls) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="loop_ns_http_"))
        cls.store = MemoryStore(tmp / "http.db")
        cls.server = _Server(cls.store)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def setUp(self) -> None:
        self.client = MemoryClient.http(self.server.base_url)

    def test_an_empty_agent_id_writes_into_the_global_namespace(self) -> None:
        self.client.remember(
            f"{TERM} global", agent_id="", external_id="http-g1",
        )
        rows = self.store.list_memories(agent_id="", external_id="http-g1")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].agent_id)

    def test_a_global_row_can_be_forgotten_by_external_id(self) -> None:
        self.client.remember(f"{TERM} global", agent_id="", external_id="http-g2")
        deleted = self.client.forget(external_id="http-g2", agent_id="")
        self.assertEqual(deleted, 1)

    def test_a_global_row_can_take_feedback_by_external_id(self) -> None:
        self.client.remember(f"{TERM} global", agent_id="", external_id="http-g3")
        self.assertTrue(
            self.client.feedback(external_id="http-g3", value="up", agent_id="")
        )


class RestRouteTests(unittest.TestCase):
    """The REST surface."""

    def setUp(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="loop_ns_rest_"))
        self.store = MemoryStore(tmp / "rest.db")
        self.client = TestClient(create_app(self.store, static_dir=None))

    def test_an_empty_agent_id_writes_into_the_global_namespace(self) -> None:
        resp = self.client.post(
            "/api/v1/memories",
            json={"text": f"{TERM} global", "agent_id": "", "external_id": "rest-g1"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        rows = self.store.list_memories(agent_id="", external_id="rest-g1")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].agent_id)

    def test_a_global_row_can_be_forgotten_by_external_id(self) -> None:
        self.client.post(
            "/api/v1/memories",
            json={"text": f"{TERM} global", "agent_id": "", "external_id": "rest-g2"},
        )
        resp = self.client.request(
            "DELETE", "/api/v1/memories",
            params={"external_id": "rest-g2", "agent_id": ""},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json().get("deleted"), 1)

    def test_a_global_row_can_take_feedback_by_external_id(self) -> None:
        self.client.post(
            "/api/v1/memories",
            json={"text": f"{TERM} global", "agent_id": "", "external_id": "rest-g3"},
        )
        resp = self.client.post(
            "/api/v1/memories/feedback",
            json={"external_id": "rest-g3", "agent_id": "", "value": "up"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json().get("ok"))

    def test_a_foreign_namespace_cannot_delete_a_global_row_by_external_id(self) -> None:
        self.client.post(
            "/api/v1/memories",
            json={"text": f"{TERM} global", "agent_id": "", "external_id": "rest-g4"},
        )
        resp = self.client.request(
            "DELETE", "/api/v1/memories",
            params={"external_id": "rest-g4", "agent_id": "agent-b"},
        )
        self.assertEqual(resp.status_code, 404, resp.text)
        rows = self.store.list_memories(agent_id="", external_id="rest-g4")
        self.assertEqual(len(rows), 1)


class McpToolTests(unittest.TestCase):
    """The MCP tools.

    The MCP server is started once per client, so ``LOOP_MEMORY_AGENT_ID``
    is the session identity.  The tools must keep two things apart:
    the argument being *absent* (fall back to the session identity) and
    the argument being *explicitly empty* (the global namespace).
    """

    def setUp(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="loop_ns_mcp_"))
        self._prev_db = os.environ.get("LOOP_MEMORY_DB")
        self._prev_agent = os.environ.get("LOOP_MEMORY_AGENT_ID")
        os.environ["LOOP_MEMORY_DB"] = str(tmp / "mcp.db")
        os.environ["LOOP_MEMORY_AGENT_ID"] = "ctx-agent"
        from loop_memory import mcp

        self.mcp = mcp
        self.store = mcp._store()

    def tearDown(self) -> None:
        for key, prev in (
            ("LOOP_MEMORY_DB", self._prev_db),
            ("LOOP_MEMORY_AGENT_ID", self._prev_agent),
        ):
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev

    @staticmethod
    def _text(result) -> str:
        return result[0].get("text", "")

    def test_an_explicit_empty_agent_id_writes_into_the_global_namespace(self) -> None:
        self.mcp.tool_remember({
            "text": f"{TERM} global", "external_id": "mcp-g1", "agent_id": "",
        })
        rows = self.store.list_memories(agent_id="", external_id="mcp-g1")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].agent_id)

    def test_an_absent_agent_id_writes_into_the_session_namespace(self) -> None:
        self.mcp.tool_remember({
            "text": f"{TERM} scoped", "external_id": "mcp-g2",
        })
        rows = self.store.list_memories(agent_id="ctx-agent", external_id="mcp-g2")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].agent_id, "ctx-agent")

    def test_a_global_row_can_be_forgotten_by_external_id(self) -> None:
        self.mcp.tool_remember({
            "text": f"{TERM} global", "external_id": "mcp-g3", "agent_id": "",
        })
        out = self._text(self.mcp.tool_forget({
            "external_id": "mcp-g3", "agent_id": "",
        }))
        self.assertIn("deleted=1", out)

    def test_a_global_row_can_take_feedback_by_external_id(self) -> None:
        self.mcp.tool_remember({
            "text": f"{TERM} global", "external_id": "mcp-g4", "agent_id": "",
        })
        out = self._text(self.mcp.tool_feedback({
            "external_id": "mcp-g4", "agent_id": "", "value": "up",
        }))
        self.assertIn("feedback(up)", out)

    def test_a_session_row_is_still_addressed_without_an_agent_id(self) -> None:
        self.mcp.tool_remember({
            "text": f"{TERM} scoped", "external_id": "mcp-g5",
        })
        out = self._text(self.mcp.tool_forget({"external_id": "mcp-g5"}))
        self.assertIn("deleted=1", out)

    def test_forget_does_not_reach_into_the_global_namespace_by_default(self) -> None:
        self.mcp.tool_remember({
            "text": f"{TERM} global", "external_id": "mcp-g6", "agent_id": "",
        })
        out = self._text(self.mcp.tool_forget({"external_id": "mcp-g6"}))
        self.assertIn("No memory matches", out)
        rows = self.store.list_memories(agent_id="", external_id="mcp-g6")
        self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
