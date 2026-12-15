"""One ``source``, one meaning, on every recall path
(audit 2026-12-15, loop-memory 0.4.26).

Loop Memory has two recall paths -- the legacy ``recall()`` and the
RRF-fused ``recall_hybrid()`` -- and they answered the same question
*differently*:

* ``recall_hybrid()`` dropped the memories that came from another
  watcher when the caller asked for one source;
* ``recall()`` returned them all.

So the MCP server (which uses the legacy path) and the HTTP surface
(which uses the hybrid path) disagreed about what ``source=`` means,
and the same agent got a different answer depending on how it asked.

The MCP tool made it worse: it sent the caller's **identity**
(``LOOP_MEMORY_AGENT_ID``) as the ``source`` argument. An identity is
not a content filter -- and because the two paths read that argument
differently, the answer depended on which path the deployment took.

The fix splits the two jobs apart:

* ``source`` -- restrict the *memories* to one watcher. Both paths
  apply it, with the same rule.
* ``wiki_scope`` -- the wiki's **visibility** token (the client
  tokens "codex" / "claude" / "hermes" / "openclaw" plus "global" and
  "all"; see ``loop_memory/wiki/scope.py``). It defaults to
  ``source``, so every existing caller is unchanged.

The memory pool itself stays shared -- the watchers write global rows
(a NULL ``agent_id``) and the **namespace** (``agent_id`` /
``user_id``) is what narrows them.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest

from loop_memory.storage.sqlite_store import MemoryStore


class RecallSourceAgreementTests(unittest.TestCase):
    """The two recall paths must answer the same question alike."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-src-")
        self.store = MemoryStore(os.path.join(self.tmp, "src.db"))
        self.base = time.time()
        self.codex = self.store.upsert_memory(
            id="cx", kind="fact", text="the deploy pipeline runs on github actions",
            source="codex", importance=0.6,
            created_at=self.base, updated_at=self.base,
        )
        self.claude = self.store.upsert_memory(
            id="cl", kind="fact", text="the deploy pipeline runs on github actions",
            source="claude", importance=0.6,
            created_at=self.base + 1, updated_at=self.base + 1,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ids(self, result) -> set:
        return {m["id"] for m in result["memories"]}

    # --- the regression ------------------------------------------------

    def test_the_two_paths_agree(self) -> None:
        legacy = self.store.recall("deploy pipeline", limit=10, source="codex")
        hybrid = self.store.recall_hybrid("deploy pipeline", limit=10, source="codex")
        self.assertEqual(self._ids(legacy), self._ids(hybrid))
        self.assertEqual(self._ids(legacy), {"cx"})

    def test_the_legacy_path_honours_the_source(self) -> None:
        """Before, the legacy path returned every watcher's memories."""
        r = self.store.recall("deploy pipeline", limit=10, source="codex")
        self.assertEqual(self._ids(r), {"cx"}, f"got {self._ids(r)}")

    def test_the_legacy_path_without_a_source_keeps_the_shared_pool(self) -> None:
        r = self.store.recall("deploy pipeline", limit=10)
        self.assertEqual(self._ids(r), {"cx", "cl"})

    def test_a_sub_source_counts_as_its_parent(self) -> None:
        """``codex/thread-1`` belongs to ``codex``."""
        self.store.upsert_memory(
            id="cx-sub", kind="fact", text="the deploy pipeline runs on github actions",
            source="codex/thread-1", importance=0.6,
            created_at=self.base + 2, updated_at=self.base + 2,
        )
        r = self.store.recall("deploy pipeline", limit=10, source="codex")
        self.assertEqual(self._ids(r), {"cx", "cx-sub"})

    # --- the wiki scope is its own argument -----------------------------

    def test_the_wiki_scope_is_independent_of_the_source(self) -> None:
        """The wiki's visibility token is not the memory source."""
        self.store.upsert_wiki_page(
            slug="claude-only", title="Claude only", body="a deploy note",
            scope="claude",
        )
        self.store.upsert_wiki_page(
            slug="codex-only", title="Codex only", body="a deploy note",
            scope="codex",
        )
        r = self.store.recall(
            "deploy", limit=10, source="codex", wiki_scope="claude",
        )
        self.assertEqual(self._ids(r), {"cx"})
        slugs = {w.get("slug") for w in r["wiki"]}
        self.assertIn("claude-only", slugs)
        self.assertNotIn("codex-only", slugs)

    def test_the_wiki_scope_defaults_to_the_source(self) -> None:
        self.store.upsert_wiki_page(
            slug="claude-only", title="Claude only", body="a deploy note",
            scope="claude",
        )
        r = self.store.recall("deploy", limit=10, source="codex")
        slugs = {w.get("slug") for w in r["wiki"]}
        self.assertNotIn("claude-only", slugs)

    def test_the_hybrid_path_honours_the_wiki_scope_too(self) -> None:
        self.store.upsert_wiki_page(
            slug="claude-only", title="Claude only", body="a deploy note",
            scope="claude",
        )
        r = self.store.recall_hybrid(
            "deploy", limit=10, source="codex", wiki_scope="claude",
        )
        slugs = {w.get("slug") for w in r["wiki"]}
        self.assertIn("claude-only", slugs)
        self.assertEqual(self._ids(r), {"cx"})

    def test_without_a_source_the_wiki_is_unscoped(self) -> None:
        self.store.upsert_wiki_page(
            slug="claude-only", title="Claude only", body="a deploy note",
            scope="claude",
        )
        r = self.store.recall("deploy", limit=10)
        slugs = {w.get("slug") for w in r["wiki"]}
        self.assertIn("claude-only", slugs)


class McpRecallSourceTests(unittest.TestCase):
    """The MCP tool must not send the caller's identity as a filter."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-mcp-")
        self.db = os.path.join(self.tmp, "mcp.db")
        self.store = MemoryStore(self.db)
        self.base = time.time()
        self.store.upsert_memory(
            id="cx", kind="fact", text="the deploy pipeline runs on github actions",
            source="codex", importance=0.6,
            created_at=self.base, updated_at=self.base,
        )
        self.store.upsert_memory(
            id="cl", kind="fact", text="the deploy pipeline runs on github actions",
            source="claude", importance=0.6,
            created_at=self.base + 1, updated_at=self.base + 1,
        )
        self.prev_db = os.environ.get("LOOP_MEMORY_DB")
        self.prev_agent = os.environ.get("LOOP_MEMORY_AGENT_ID")
        os.environ["LOOP_MEMORY_DB"] = self.db
        os.environ["LOOP_MEMORY_AGENT_ID"] = "codex"

    def tearDown(self) -> None:
        if self.prev_db is None:
            os.environ.pop("LOOP_MEMORY_DB", None)
        else:
            os.environ["LOOP_MEMORY_DB"] = self.prev_db
        if self.prev_agent is None:
            os.environ.pop("LOOP_MEMORY_AGENT_ID", None)
        else:
            os.environ["LOOP_MEMORY_AGENT_ID"] = self.prev_agent
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _text(rows) -> str:
        parts = []
        for row in rows:
            parts.append(str(row.get("text") or row.get("content") or ""))
        return "\n".join(parts)

    def test_the_shared_pool_stays_shared(self) -> None:
        """The agent's id is an identity, not a content filter."""
        from loop_memory.mcp import tool_recall
        rows = tool_recall({"query": "deploy pipeline", "limit": 10})
        blob = self._text(rows)
        self.assertIn("deploy pipeline", blob)
        # Both watchers wrote the same text, so the answer must not
        # have been narrowed to one of them.
        self.assertEqual(blob.count("the deploy pipeline runs on github actions"), 2,
                         f"the shared pool was narrowed:\n{blob}")

    def test_an_explicit_source_narrows_the_memories(self) -> None:
        from loop_memory.mcp import tool_recall
        rows = tool_recall({
            "query": "deploy pipeline", "limit": 10, "source": "codex",
        })
        blob = self._text(rows)
        self.assertEqual(blob.count("the deploy pipeline runs on github actions"), 1,
                         f"an explicit source did not narrow the answer:\n{blob}")


if __name__ == "__main__":
    unittest.main()
