"""A fact keeps its sign, a timestamp keeps its unit, and a bundle
does not follow a link (audit 2026-12-21, loop-memory 0.4.28).

Four defects, all reproduced before the fix:

**A. The claim signature dropped the sign.** The 0.4.25 near-duplicate
fold decides that two rows state the same fact by comparing their
*claim signatures* -- the comparison operators and the numbers they
contain.  The numbers were read without their sign, so "the retry
budget is -1" and "the retry budget is 1" had the **same** signature
and the fold kept only the newer one: the agent asked about the budget
and was told the opposite value, with nothing to notice.  The same
hole swallowed the dashes of a long option ("--verbose" looked like
the word "verbose").

**B. The export followed a planted symlink.** ``open(path, "w")``
follows a link, so a symlink planted at ``MEMORY.md`` or
``pages/<slug>.md`` received the bundle and the export wrote wherever
the link pointed.

**C. A millisecond timestamp won every comparison.** The timestamps a
caller sets are taken at face value, so a caller that passed
milliseconds (``Date.now()``) stored a row a thousand times too far in
the future: it sorted to the front of every ordering and won the
``latest_only`` fold even when it was older in reality.

**D. Every recall sorted every matching row into a temp file.** The
recall query orders by (score, importance, created_at) and the LIKE
backstop by (importance, created_at); with only single-column
indexes SQLite had no index to answer either order and sorted the
whole candidate set into a temporary B-tree on **every** recall.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from loop_memory.export.memory_md import export_bundle
from loop_memory.storage.sqlite_store import MemoryStore

# The new helpers are imported defensively so that the *behavioural*
# cases below still run -- and fail -- against an older checkout
# instead of erroring out on the import.
try:  # pragma: no cover - the module is new in 0.4.28
    from loop_memory.storage.atomic_write import atomic_writer, write_text_atomic
except ImportError:  # pragma: no cover
    atomic_writer = write_text_atomic = None

try:  # pragma: no cover - the module is new in 0.4.28
    from loop_memory.storage.epochs import normalise_epoch
except ImportError:  # pragma: no cover
    normalise_epoch = None

from loop_memory.storage.identity import claim_signature, numeric_literals

try:  # pragma: no cover - the helper is new in 0.4.28
    from loop_memory.storage.identity import long_options
except ImportError:  # pragma: no cover
    long_options = None


class ClaimSignTests(unittest.TestCase):
    """Defect A -- the sign and the dashes are part of the claim."""

    def test_a_signed_number_is_a_different_claim(self) -> None:
        self.assertNotEqual(
            claim_signature("the retry budget is -1"),
            claim_signature("the retry budget is 1"),
        )

    def test_the_numeric_literals_keep_the_sign(self) -> None:
        self.assertEqual(numeric_literals("-1"), ("-1",))
        self.assertEqual(numeric_literals("1"), ("1",))
        self.assertEqual(numeric_literals("+5"), ("5",))

    def test_a_hyphenated_word_is_not_a_negative_number(self) -> None:
        """``version-2`` is the number 2, not the number -2."""
        self.assertEqual(numeric_literals("version-2"), ("2",))
        self.assertEqual(numeric_literals("a - 1"), ("1",))

    def test_a_long_option_is_a_different_claim(self) -> None:
        if long_options is None:
            self.skipTest("the long-option helper is new in 0.4.28")
        self.assertEqual(long_options("run with --verbose output"), ("--verbose",))
        self.assertNotEqual(
            claim_signature("run the build with --verbose output"),
            claim_signature("run the build with verbose output"),
        )


class ClaimFoldTests(unittest.TestCase):
    """Defect A, end to end: the fold must not answer the other claim."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-claim-")
        self.store = MemoryStore(os.path.join(self.tmp, "claim.db"))
        self.now = time.time()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _texts(self, result):
        return [m["text"] for m in result["memories"]]

    def test_opposite_signed_numbers_stay_apart(self) -> None:
        self.store.upsert_memory(
            id="neg", kind="fact",
            text="the retry budget is -1 when the queue is empty",
            created_at=self.now - 100, updated_at=self.now - 100,
        )
        self.store.upsert_memory(
            id="pos", kind="fact",
            text="the retry budget is 1 when the queue is empty",
            created_at=self.now, updated_at=self.now,
        )
        r = self.store.recall("retry budget queue empty", limit=10, latest_only=True)
        self.assertEqual(len(self._texts(r)), 2, f"got {self._texts(r)}")

    def test_a_long_option_stays_apart(self) -> None:
        self.store.upsert_memory(
            id="opt", kind="fact", text="run the build with --verbose output please",
            created_at=self.now - 100, updated_at=self.now - 100,
        )
        self.store.upsert_memory(
            id="word", kind="fact", text="run the build with verbose output please",
            created_at=self.now, updated_at=self.now,
        )
        r = self.store.recall("run build verbose output", limit=10, latest_only=True)
        self.assertEqual(len(self._texts(r)), 2, f"got {self._texts(r)}")

    def test_a_plain_near_duplicate_still_folds(self) -> None:
        """The 0.4.25 contract must survive the fix."""
        self.store.upsert_memory(
            id="a", kind="fact", text="the api returns 500 on every request",
            created_at=self.now - 100, updated_at=self.now - 100,
        )
        self.store.upsert_memory(
            id="b", kind="fact", text="the api returns 500 on every request again",
            created_at=self.now, updated_at=self.now,
        )
        r = self.store.recall("api returns 500", limit=10, latest_only=True)
        texts = self._texts(r)
        self.assertEqual(len(texts), 1, f"got {texts}")
        self.assertIn("again", texts[0])

    def test_opposite_comparison_operators_still_stay_apart(self) -> None:
        """The 0.4.25 operator rule must survive the fix."""
        self.store.upsert_memory(
            id="gt", kind="fact", text="retries > 0 means the request failed",
            created_at=self.now - 100, updated_at=self.now - 100,
        )
        self.store.upsert_memory(
            id="lt", kind="fact", text="retries < 0 means the request failed",
            created_at=self.now, updated_at=self.now,
        )
        r = self.store.recall("retries request failed", limit=10, latest_only=True)
        self.assertEqual(len(self._texts(r)), 2, f"got {self._texts(r)}")


class ExportSymlinkTests(unittest.TestCase):
    """Defect B -- a bundle does not follow a planted link."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-export-")
        self.store = MemoryStore(os.path.join(self.tmp, "exp.db"))
        self.store.upsert_wiki_page(
            slug="secret", title="Secret", body="sensitive body text",
            scope="global",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _victim(self, name: str):
        path = Path(self.tmp) / name
        path.write_text("original content\n", encoding="utf-8")
        return path

    def test_the_okf_export_does_not_follow_a_symlink(self) -> None:
        victim = self._victim("VICTIM1.txt")
        out = Path(self.tmp) / "okf"
        out.mkdir()
        (out / "index.md").symlink_to(victim)
        self.store.export_okf(str(out))
        self.assertEqual(victim.read_text(), "original content\n")
        self.assertFalse((out / "index.md").is_symlink())

    def test_the_memory_bundle_does_not_follow_a_symlink(self) -> None:
        victim = self._victim("VICTIM2.txt")
        out = Path(self.tmp) / "bundle"
        out.mkdir()
        (out / "MEMORY.md").symlink_to(victim)
        export_bundle(self.store, str(out))
        self.assertEqual(victim.read_text(), "original content\n")
        self.assertFalse((out / "MEMORY.md").is_symlink())

    def test_the_page_files_do_not_follow_a_symlink(self) -> None:
        victim = self._victim("VICTIM3.txt")
        out = Path(self.tmp) / "bundle2"
        out.mkdir()
        (out / "pages").mkdir()
        (out / "pages" / "secret.md").symlink_to(victim)
        export_bundle(self.store, str(out))
        self.assertEqual(victim.read_text(), "original content\n")
        self.assertFalse((out / "pages" / "secret.md").is_symlink())

    def test_a_failed_write_leaves_the_previous_file(self) -> None:
        """The replacement is atomic: the old file survives a failure."""
        if write_text_atomic is None:
            self.skipTest("the atomic writer is new in 0.4.28")
        target = Path(self.tmp) / "out.md"
        target.write_text("old\n", encoding="utf-8")
        with mock.patch("loop_memory.storage.atomic_write.os.replace",
                        side_effect=OSError("no space left")):
            with self.assertRaises(OSError):
                write_text_atomic(target, "new\n")
        self.assertEqual(target.read_text(), "old\n")

    def test_no_temporary_file_is_left_behind(self) -> None:
        out = Path(self.tmp) / "bundle3"
        out.mkdir()
        export_bundle(self.store, str(out))
        leftovers = [p.name for p in out.iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [], f"leftover files: {leftovers}")

    def test_the_writer_creates_the_parent(self) -> None:
        if write_text_atomic is None:
            self.skipTest("the atomic writer is new in 0.4.28")
        target = Path(self.tmp) / "deep" / "nested" / "out.md"
        write_text_atomic(target, "hello\n")
        self.assertEqual(target.read_text(), "hello\n")

    def test_atomic_writer_streams(self) -> None:
        if atomic_writer is None:
            self.skipTest("the atomic writer is new in 0.4.28")
        target = Path(self.tmp) / "stream.md"
        with atomic_writer(target) as handle:
            handle.write("one\n")
            handle.write("two\n")
        self.assertEqual(target.read_text(), "one\ntwo\n")


class EpochUnitTests(unittest.TestCase):
    """Defect C -- the store keeps one unit."""

    def setUp(self) -> None:
        if normalise_epoch is None:
            self.skipTest("the epoch helper is new in 0.4.28")
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-epoch-")
        self.store = MemoryStore(os.path.join(self.tmp, "epoch.db"))
        self.now = time.time()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_seconds_are_left_alone(self) -> None:
        self.assertEqual(normalise_epoch(self.now), self.now)
        self.assertEqual(normalise_epoch(2_500_000_000.0), 2_500_000_000.0)

    def test_milliseconds_are_converted(self) -> None:
        self.assertAlmostEqual(normalise_epoch(self.now * 1000), self.now, places=3)

    def test_microseconds_are_converted(self) -> None:
        self.assertAlmostEqual(normalise_epoch(self.now * 1e6), self.now, places=3)

    def test_nanoseconds_are_converted(self) -> None:
        self.assertAlmostEqual(normalise_epoch(self.now * 1e9), self.now, places=3)

    def test_none_stays_none(self) -> None:
        self.assertIsNone(normalise_epoch(None))

    def test_a_millisecond_timestamp_is_stored_in_seconds(self) -> None:
        self.store.upsert_memory(
            id="ms", kind="fact", text="a fact", created_at=self.now * 1000,
        )
        stored = self.store.get_memory("ms").created_at
        self.assertAlmostEqual(stored, self.now, places=3)

    def test_a_millisecond_row_does_not_win_the_fold(self) -> None:
        """The older row must not be replaced by a millisecond one."""
        self.store.upsert_memory(
            id="sec", kind="fact", text="the deploy pipeline runs on github actions",
            created_at=self.now, updated_at=self.now,
        )
        self.store.upsert_memory(
            id="ms", kind="fact", text="the deploy pipeline runs on github actions",
            created_at=self.now * 1000, updated_at=self.now * 1000,
        )
        r = self.store.recall("deploy pipeline", limit=10, latest_only=True)
        self.assertEqual([m["id"] for m in r["memories"]], ["sec"])

    def test_a_millisecond_row_does_not_sort_to_the_front(self) -> None:
        self.store.upsert_memory(
            id="sec", kind="fact", text="a fact", created_at=self.now,
            updated_at=self.now,
        )
        self.store.upsert_memory(
            id="ms", kind="fact", text="a fact", created_at=self.now * 1000,
            updated_at=self.now * 1000,
        )
        rows, _, _ = self.store.list_memories_cursor(limit=5)
        self.assertEqual([r.id for r in rows], ["sec", "ms"])

    def test_the_session_timestamps_are_normalised(self) -> None:
        s = self.store.upsert_session(
            source="codex", external_id="s1", title="a session",
            started_at=self.now * 1000, ended_at=self.now * 1000,
        )
        self.assertAlmostEqual(s.started_at, self.now, places=3)


class RecallIndexTests(unittest.TestCase):
    """Defect D -- the recall does not sort into a temp file."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-index-")
        self.store = MemoryStore(os.path.join(self.tmp, "idx.db"))
        for i in range(60):
            self.store.upsert_memory(
                id=f"m-{i:03d}", kind="fact",
                text=f"the deploy pipeline runs on github actions ({i})",
                importance=0.5,
            )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _plans(self) -> list[str]:
        """The query plans of the statements a recall really runs.

        The statements are captured from the store's own connections
        (it opens one per call), so the plan is the plan of the
        shipped query -- not of a copy of it that could drift.
        """
        statements: list[str] = []
        real_connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with mock.patch("sqlite3.connect", side_effect=traced_connect):
            self.store.recall("deploy pipeline", limit=5)

        plans: list[str] = []
        with self.store._conn() as c:
            for sql in statements:
                if not sql.lstrip().upper().startswith("SELECT"):
                    continue
                try:
                    for row in c.execute("EXPLAIN QUERY PLAN " + sql):
                        plans.append(str(row[-1]))
                except sqlite3.Error:  # pragma: no cover - defensive
                    continue
        return plans

    def test_the_recall_does_not_use_a_temp_b_tree(self) -> None:
        plans = self._plans()
        self.assertTrue(plans, "no query plan was captured")
        offenders = [p for p in plans if "TEMP B-TREE" in p]
        self.assertEqual(offenders, [], f"the recall still sorts: {offenders}")

    def test_the_rank_indexes_exist(self) -> None:
        with self.store._conn() as c:
            names = {
                r["name"] for r in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
        self.assertIn("idx_mem_rank", names)
        self.assertIn("idx_mem_imp_rank", names)


if __name__ == "__main__":
    unittest.main()
