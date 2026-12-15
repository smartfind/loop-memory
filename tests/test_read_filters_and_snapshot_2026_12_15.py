"""Every read filter belongs in the query, and a backup survives a
failed replacement (audit 2026-12-15, loop-memory 0.4.26).

Three defects, all reproduced before the fix:

**A. The ``source`` filter ran in Python, after the store's LIMIT.**
``GET /api/memories?source=codex`` asked the store for the newest
``limit * 4`` rows of *any* source, dropped the ones that did not
match, and truncated the rest to ``limit``.  A store whose newest
rows came from another watcher therefore answered with **no rows at
all** while hundreds of matching rows sat further down -- the caller
read "there is nothing here" and stopped paging.  The same branch
dropped ``session_id`` from the query and re-applied it on top, so
the two filters truncated the page twice.

**B. The documented ``offset`` was silently ignored.**  It has been
on this route since 0.3.0 and in the API reference ever since, but no
code read it: a client paging with ``?limit=5&offset=5`` got the
first page again, forever.  An unbounded ``limit=-1`` became
SQLite's ``LIMIT -1``, which means *no limit*, and dumped the whole
store.

**C. A failed snapshot replacement destroyed the previous archive.**
The snapshot was built under the system temp directory, the
destination was **unlinked**, and only then was the new file moved
in.  A cross-device move is a copy, so a copy that failed half way
left the user with no backup at all and a truncated file in its
place.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from loop_memory.serve.app import create_app
from loop_memory.storage.snapshot import SNAPSHOT_MAGIC, restore, snapshot
from loop_memory.storage.sqlite_store import MemoryStore


class MemoriesReadFilterTests(unittest.TestCase):
    """Defect A + B -- ``GET /api/memories``."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-read-")
        self.store = MemoryStore(os.path.join(self.tmp, "read.db"))
        self.client = TestClient(create_app(self.store))
        self.base = time.time()
        # 1000 rows from another watcher, all *newer* than the 50
        # rows of the watcher we ask for.
        for i in range(1000):
            self.store.upsert_memory(
                id=f"other-{i:04d}", kind="fact", text=f"other row {i}",
                source="claude", created_at=self.base + i,
                updated_at=self.base + i,
            )
        for i in range(50):
            self.store.upsert_memory(
                id=f"codex-{i:04d}", kind="fact", text=f"codex row {i}",
                source="codex", created_at=self.base - 10_000 + i,
                updated_at=self.base - 10_000 + i,
            )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- the regression ------------------------------------------------

    def test_source_filter_returns_the_matching_rows(self) -> None:
        """The page must not be empty because other sources are newer."""
        r = self.client.get("/api/memories?source=codex&limit=10")
        self.assertEqual(r.status_code, 200, r.text)
        rows = r.json()
        self.assertEqual(len(rows), 10, f"got {len(rows)}")
        self.assertTrue(rows)
        self.assertEqual({m["source"] for m in rows}, {"codex"})

    def test_source_filter_fills_the_whole_page(self) -> None:
        """All 50 matching rows, not the 50 newest of any source."""
        r = self.client.get("/api/memories?source=codex&limit=200")
        rows = r.json()
        self.assertEqual(len(rows), 50, f"got {len(rows)}")

    def test_session_filter_does_not_lose_rows(self) -> None:
        """``session_id`` is a query parameter, not a post-filter."""
        for i in range(20):
            self.store.upsert_memory(
                id=f"sess-{i:02d}", kind="fact", text=f"session row {i}",
                source="codex", session_id="sess-1",
                created_at=self.base - 20_000 + i,
                updated_at=self.base - 20_000 + i,
            )
        r = self.client.get("/api/memories?source=codex&session_id=sess-1&limit=100")
        rows = r.json()
        self.assertEqual(len(rows), 20, f"got {len(rows)}")
        self.assertEqual({m["session_id"] for m in rows}, {"sess-1"})

    def test_source_and_session_filters_combine(self) -> None:
        """Both filters, together, inside the query."""
        self.store.upsert_memory(
            id="mix-a", kind="fact", text="a", source="codex",
            session_id="s1", created_at=self.base - 30_000,
            updated_at=self.base - 30_000,
        )
        self.store.upsert_memory(
            id="mix-b", kind="fact", text="b", source="codex",
            session_id="s2", created_at=self.base - 30_001,
            updated_at=self.base - 30_001,
        )
        r = self.client.get("/api/memories?source=codex&session_id=s1&limit=100")
        ids = {m["id"] for m in r.json()}
        self.assertIn("mix-a", ids)
        self.assertNotIn("mix-b", ids)

    def test_other_sources_are_not_returned(self) -> None:
        r = self.client.get("/api/memories?source=claude&limit=5")
        rows = r.json()
        self.assertEqual(len(rows), 5)
        self.assertEqual({m["source"] for m in rows}, {"claude"})

    # --- the documented offset -----------------------------------------

    def test_offset_is_applied(self) -> None:
        """``offset`` moves the window instead of being ignored."""
        first = self.client.get("/api/memories?limit=5&offset=0").json()
        shifted = self.client.get("/api/memories?limit=5&offset=5").json()
        self.assertEqual(len(first), 5)
        self.assertEqual(len(shifted), 5)
        self.assertNotEqual(first[0]["id"], shifted[0]["id"])
        self.assertEqual(
            {m["id"] for m in first}.intersection(m["id"] for m in shifted),
            set(),
        )

    def test_offset_counts_the_filtered_rows(self) -> None:
        """The offset is applied *after* the filters, by the database."""
        page0 = self.client.get("/api/memories?source=codex&limit=5&offset=0").json()
        page1 = self.client.get("/api/memories?source=codex&limit=5&offset=5").json()
        self.assertEqual(len(page0), 5)
        self.assertEqual(len(page1), 5)
        self.assertTrue(all(m["source"] == "codex" for m in page1))
        self.assertNotEqual(page0[0]["id"], page1[0]["id"])

    def test_offset_past_the_end_returns_nothing(self) -> None:
        r = self.client.get("/api/memories?source=codex&limit=5&offset=999")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), [])

    def test_negative_offset_is_clamped(self) -> None:
        r = self.client.get("/api/memories?limit=3&offset=-10")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()), 3)

    # --- the limit ------------------------------------------------------

    def test_limit_is_clamped_to_the_maximum(self) -> None:
        """An unbounded limit must not dump the whole store."""
        r = self.client.get("/api/memories?limit=100000")
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(r.json()), 500)

    def test_a_negative_limit_does_not_mean_no_limit(self) -> None:
        """SQLite reads ``LIMIT -1`` as *no limit* -- so it is clamped."""
        r = self.client.get("/api/memories?limit=-1")
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(r.json()), 500)

    def test_the_default_page_is_unchanged(self) -> None:
        r = self.client.get("/api/memories")
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(r.json()), 200)


class StoreOffsetTests(unittest.TestCase):
    """The store carries the offset, so every caller gets it right."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-offset-")
        self.store = MemoryStore(os.path.join(self.tmp, "offset.db"))
        self.base = time.time()
        for i in range(20):
            self.store.upsert_memory(
                id=f"row-{i:02d}", kind="fact", text=f"row {i}",
                source="codex" if i % 2 else "claude",
                created_at=self.base + i, updated_at=self.base + i,
            )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_offset_skips_the_first_rows(self) -> None:
        rows = self.store.list_memories(limit=5, offset=5)
        self.assertEqual(len(rows), 5)

    def test_offset_is_applied_after_the_filters(self) -> None:
        first = self.store.list_memories(limit=2, source="codex", offset=0)
        second = self.store.list_memories(limit=2, source="codex", offset=2)
        self.assertEqual(len(first), 2)
        self.assertEqual(len(second), 2)
        self.assertNotEqual(first[0].id, second[0].id)
        self.assertTrue(all(r.source == "codex" for r in first + second))

    def test_offset_past_the_end_returns_nothing(self) -> None:
        self.assertEqual(self.store.list_memories(limit=5, offset=999), [])

    def test_negative_offset_is_clamped(self) -> None:
        rows = self.store.list_memories(limit=3, offset=-5)
        self.assertEqual(len(rows), 3)


class SessionRouteLimitTests(unittest.TestCase):
    """Defect B -- the session read routes are bounded too."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-sess-")
        self.store = MemoryStore(os.path.join(self.tmp, "sess.db"))
        self.client = TestClient(create_app(self.store))
        for i in range(600):
            self.store.upsert_memory(
                id=f"m-{i:04d}", kind="fact", text=f"row {i}",
                session_id="s1", created_at=time.time() + i,
                updated_at=time.time() + i,
            )
        for i in range(600):
            self.store.upsert_session(
                source="codex", external_id=f"s-{i:04d}",
                title=f"session {i}",
                started_at=time.time() + i, ended_at=time.time() + i,
                message_count=1,
            )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_session_memories_limit_is_clamped(self) -> None:
        r = self.client.get("/api/sessions/s1/memories?limit=-1")
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(r.json()), 500)

    def test_session_memories_honours_a_normal_limit(self) -> None:
        r = self.client.get("/api/sessions/s1/memories?limit=10")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()), 10)

    def test_sessions_limit_is_clamped(self) -> None:
        r = self.client.get("/api/sessions?limit=-1")
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(r.json()), 500)


class SnapshotAtomicityTests(unittest.TestCase):
    """Defect C -- a failed replacement keeps the previous archive."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-snap-")
        self.store = MemoryStore(os.path.join(self.tmp, "live", "snap.db"))
        self.store.upsert_memory(kind="fact", text="a fact worth keeping")
        # The archive lives in its own directory, so "what is left
        # behind" is a meaningful question.
        self.out_dir = Path(self.tmp) / "archives"
        self.out_dir.mkdir()
        self.out = self.out_dir / "backup.sqlite"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_old_archive(self) -> bytes:
        self.out.write_bytes(b"the previous archive")
        return self.out.read_bytes()

    def test_a_failed_replacement_keeps_the_old_archive(self) -> None:
        """The destination survives a failure of the final placement."""
        old = self._write_old_archive()
        boom = OSError("no space left on device")
        with mock.patch("loop_memory.storage.snapshot.os.replace", side_effect=boom), \
             mock.patch("loop_memory.storage.snapshot.shutil.move", side_effect=boom):
            with self.assertRaises(OSError):
                snapshot(self.store, self.out)
        self.assertTrue(self.out.exists(), "the previous archive was destroyed")
        self.assertEqual(self.out.read_bytes(), old)

    def test_a_failed_replacement_leaves_no_partial_file(self) -> None:
        """Nothing half-written is left in the destination's directory."""
        self._write_old_archive()
        boom = OSError("boom")
        with mock.patch("loop_memory.storage.snapshot.os.replace", side_effect=boom):
            with self.assertRaises(OSError):
                snapshot(self.store, self.out)
        leftovers = [
            p.name for p in self.out_dir.iterdir()
            if p.name != self.out.name
        ]
        self.assertEqual(leftovers, [], f"leftover files: {leftovers}")

    def test_the_snapshot_replaces_the_previous_archive(self) -> None:
        self._write_old_archive()
        result = snapshot(self.store, self.out)
        self.assertGreater(result["size_bytes"], 0)
        self.assertTrue(self.out.exists())
        with open(self.out, "rb") as fh:
            head = fh.read(16)
        self.assertEqual(head[:15], b"SQLite format 3")

    def test_the_snapshot_leaves_no_temp_directory_behind(self) -> None:
        snapshot(self.store, self.out)
        leftovers = [
            p.name for p in self.out_dir.iterdir()
            if p.name != self.out.name
        ]
        self.assertEqual(leftovers, [], f"leftover files: {leftovers}")

    def test_the_snapshot_is_restorable(self) -> None:
        snapshot(self.store, self.out)
        other = MemoryStore(os.path.join(self.tmp, "live", "other.db"))
        result = restore(other, self.out)
        self.assertGreater(result["tables"].get("memories", 0), 0)
        self.assertIsNotNone(other.get_memory(
            self.store.list_memories(limit=1)[0].id
        ))

    def test_a_snapshot_into_a_new_directory(self) -> None:
        target = self.out_dir / "nested" / "deep" / "backup.sqlite"
        snapshot(self.store, target)
        self.assertTrue(target.exists())


class SnapshotMagicTests(unittest.TestCase):
    def test_a_foreign_file_is_refused(self) -> None:
        tmp = tempfile.mkdtemp(prefix="loop-mem-magic-")
        try:
            store = MemoryStore(os.path.join(tmp, "m.db"))
            bogus = Path(tmp) / "bogus.sqlite"
            bogus.write_bytes(b"not a snapshot")
            with self.assertRaises(ValueError):
                restore(store, bogus)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_magic_constant_is_stable(self) -> None:
        self.assertEqual(SNAPSHOT_MAGIC, "loop_memory_snapshot_v1")


if __name__ == "__main__":
    unittest.main()
