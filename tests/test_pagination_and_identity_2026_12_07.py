"""Every row reachable, every fact distinct (audit 2026-12-07, 0.4.25).

Two defects, both reproduced before the fix and both borrowed from
upstream releases in the 2026-11-30 .. 2026-12-06 window:

**A. The cursor walk skipped rows.** ``list_memories_cursor()``
compared the boundary row's ``created_at`` alone and ordered by
``created_at`` alone.  ``created_at`` is caller-settable
(``remember(created_at=...)`` / ``POST /api/v1/memories``), so a batch
of rows can share one timestamp.  The page boundary landed *inside*
that tie group and the rest of the group was unreachable: a walk over
10 tied rows returned 3 of them and the other 7 could never be paged
in.  honcho v3.8.0 (#1619) fixed the same class of bug -- "a walk
that follows it does not skip or repeat rows while the list changes".
The fix is a composite key: ``(created_at, id)``.

**B. The near-duplicate fold merged opposite facts.**  The fold
compared rows with the *recall* tokenizer, which drops punctuation
and every token shorter than two characters.  So ``"retries > 0 ..."``
and ``"retries < 0 ..."`` tokenised identically (Jaccard 1.0) and the
newer row silently replaced the older one -- the agent asked one
question and got another answer, with no error anywhere.  claude-mem
learned the same lesson (v17.2.3, #6747): "standalone comparison
operators are now part of the title's identity".
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from fastapi.testclient import TestClient

from loop_memory.jobs.dream import dream
from loop_memory.serve.app import create_app
from loop_memory.storage.identity import (
    claim_signature,
    comparison_operators,
    identity_tokens,
    numeric_literals,
)
from loop_memory.storage.sqlite_store import MemoryStore

# A timestamp shared by a whole batch of rows.
TIE = 1_700_000_000.0


class CursorWalkTests(unittest.TestCase):
    """Defect A: the cursor must reach every row, ties included."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-cursor-")
        self.store = MemoryStore(os.path.join(self.tmp, "cursor.db"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed(self, ids, created_at):
        for mid in ids:
            self.store.upsert_memory(
                id=mid, kind="fact", text=f"row {mid}",
                created_at=created_at, updated_at=created_at,
            )

    def _walk_desc(self, limit=3):
        seen, cursor, pages = [], None, 0
        while pages < 50:
            rows, nxt, _ = self.store.list_memories_cursor(
                limit=limit, before_id=cursor,
            )
            pages += 1
            if not rows:
                break
            seen.extend(r.id for r in rows)
            cursor = nxt
            if not cursor:
                break
        return seen

    def _walk_asc(self, first_id, limit=3):
        seen, cursor, pages = [], first_id, 0
        while pages < 50:
            rows, _, nxt = self.store.list_memories_cursor(
                limit=limit, after_id=cursor,
            )
            pages += 1
            if not rows:
                break
            seen.extend(r.id for r in rows)
            cursor = nxt
            if not cursor:
                break
        return seen

    # --- the regression ------------------------------------------------

    def test_tied_created_at_rows_are_all_reachable(self) -> None:
        """Ten rows on one timestamp: the walk must see ten."""
        ids = [f"tie-{i:02d}" for i in range(10)]
        self._seed(ids, TIE)
        seen = self._walk_desc(limit=3)
        self.assertEqual(len(seen), 10, f"got {seen}")
        self.assertEqual(len(set(seen)), 10, f"got {seen}")
        self.assertEqual(set(seen), set(ids))

    def test_tied_created_at_rows_are_all_reachable_ascending(self) -> None:
        """Same, walking forward from the oldest row."""
        ids = [f"tie-{i:02d}" for i in range(10)]
        self._seed(ids, TIE)
        seen = self._walk_asc("tie-00", limit=3)
        self.assertEqual(len(seen), 9, f"got {seen}")
        self.assertEqual(len(set(seen)), 9, f"got {seen}")

    def test_page_size_that_splits_a_tie_group(self) -> None:
        """A page boundary inside a tie group must not swallow rows."""
        self._seed([f"tie-{i:02d}" for i in range(5)], TIE)
        self._seed([f"uniq-{i:02d}" for i in range(5)], TIE + 1.0)
        for limit in (1, 2, 3, 4, 7):
            with self.subTest(limit=limit):
                seen = self._walk_desc(limit=limit)
                self.assertEqual(len(seen), 10, f"limit={limit} got {seen}")
                self.assertEqual(len(set(seen)), 10, f"limit={limit} got {seen}")

    def test_mixed_tie_and_unique_rows(self) -> None:
        """Tied groups interleaved with unique timestamps."""
        self._seed(["a1", "a2"], TIE)
        self._seed(["b1"], TIE + 1.0)
        self._seed(["c1", "c2", "c3"], TIE + 2.0)
        self._seed(["d1"], TIE + 3.0)
        seen = self._walk_desc(limit=2)
        self.assertEqual(len(seen), 7, f"got {seen}")
        self.assertEqual(len(set(seen)), 7, f"got {seen}")

    def test_concurrent_insert_does_not_disturb_the_walk(self) -> None:
        """Rows written during a walk must not push old rows away."""
        self._seed([f"old-{i:02d}" for i in range(6)], TIE)
        seen, cursor = [], None
        for _ in range(50):
            rows, nxt, _ = self.store.list_memories_cursor(
                limit=2, before_id=cursor,
            )
            if not rows:
                break
            seen.extend(r.id for r in rows)
            cursor = nxt
            # A new row arrives between pages.
            self.store.upsert_memory(
                id=f"new-{len(seen):02d}", kind="fact", text="fresh row",
                created_at=TIE + 100.0, updated_at=TIE + 100.0,
            )
            if not cursor:
                break
        old = {f"old-{i:02d}" for i in range(6)}
        self.assertTrue(old.issubset(set(seen)), f"got {seen}")
        self.assertEqual(len(seen), len(set(seen)), f"got {seen}")

    # --- the cursor contract that must not regress -------------------

    def test_cursor_stays_strict(self) -> None:
        """``before_id`` / ``after_id`` remain exclusive boundaries."""
        self._seed(["x1", "x2", "x3"], TIE)
        rows, _, _ = self.store.list_memories_cursor(
            limit=10, before_id="x2",
        )
        self.assertNotIn("x2", [r.id for r in rows])
        rows, _, _ = self.store.list_memories_cursor(
            limit=10, after_id="x2",
        )
        self.assertNotIn("x2", [r.id for r in rows])

    def test_unknown_cursor_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.store.list_memories_cursor(before_id="nope")
        with self.assertRaises(ValueError):
            self.store.list_memories_cursor(after_id="nope")

    def test_single_row_store(self) -> None:
        self._seed(["only"], TIE)
        seen = self._walk_desc(limit=5)
        self.assertEqual(seen, ["only"])

    def test_http_endpoint_walk_reaches_every_tied_row(self) -> None:
        """The defect was visible through the public endpoint too."""
        client = TestClient(create_app(self.store))
        self._seed([f"tie-{i:02d}" for i in range(10)], TIE)
        seen, cursor = [], None
        for _ in range(20):
            qs = "/api/memories/page?limit=3"
            if cursor:
                qs += f"&before_id={cursor}"
            r = client.get(qs)
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            seen.extend(m["id"] for m in body["rows"])
            cursor = body["next_before_id"]
            if not cursor:
                break
        self.assertEqual(len(seen), 10, f"got {seen}")
        self.assertEqual(len(set(seen)), 10, f"got {seen}")


class ClaimIdentityTests(unittest.TestCase):
    """Defect B: opposite facts must stay apart."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-identity-")
        self.store = MemoryStore(os.path.join(self.tmp, "identity.db"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _texts(self, result):
        return [m["text"] for m in result["memories"]]

    def _two(self, older: str, newer: str):
        self.store.upsert_memory(
            id="older", kind="fact", text=older,
            created_at=100.0, updated_at=100.0,
        )
        self.store.upsert_memory(
            id="newer", kind="fact", text=newer,
            created_at=200.0, updated_at=200.0,
        )

    # --- the regression ------------------------------------------------

    def test_opposite_operators_are_not_collapsed(self) -> None:
        """``retries > 0`` and ``retries < 0`` are different facts."""
        self._two(
            "retries > 0 means the request failed",
            "retries < 0 means the request failed",
        )
        r = self.store.recall("retries request failed", limit=10, latest_only=True)
        texts = self._texts(r)
        self.assertEqual(len(texts), 2, f"got {texts}")

    def test_not_equal_versus_equal_is_not_collapsed(self) -> None:
        self._two(
            "the status != ok means the request failed",
            "the status = ok means the request succeeded",
        )
        r = self.store.recall("status request", limit=10, latest_only=True)
        self.assertEqual(len(self._texts(r)), 2, f"got {self._texts(r)}")

    def test_different_numbers_are_not_collapsed(self) -> None:
        """Same operator, different number: still two facts."""
        self._two(
            "retries > 0 means the request failed",
            "retries > 5 means the request failed",
        )
        r = self.store.recall("retries request failed", limit=10, latest_only=True)
        self.assertEqual(len(self._texts(r)), 2, f"got {self._texts(r)}")

    def test_latest_only_agrees_with_the_full_recall(self) -> None:
        """``latest_only`` must not drop a row the full recall keeps."""
        self._two(
            "retries > 0 means the request failed",
            "retries < 0 means the request failed",
        )
        full = self.store.recall("retries request failed", limit=10)
        latest = self.store.recall(
            "retries request failed", limit=10, latest_only=True,
        )
        self.assertEqual(len(self._texts(full)), 2)
        self.assertEqual(len(self._texts(latest)), 2)

    def test_hybrid_path_keeps_opposite_facts(self) -> None:
        """The hybrid (BM25 + semantic) path applies the same rule."""
        self._two(
            "retries > 0 means the request failed",
            "retries < 0 means the request failed",
        )
        r = self.store.recall_hybrid(
            "retries request failed", limit=10, latest_only=True,
        )
        self.assertEqual(len(self._texts(r)), 2, f"got {self._texts(r)}")

    # --- the contract that must not regress ---------------------------

    def test_plain_near_duplicates_still_collapse(self) -> None:
        """The 0.4.16 near-duplicate fold still folds paraphrases."""
        self._two(
            "the api returns 500 on every request",
            "the api returns 500 on every request again",
        )
        r = self.store.recall("api returns 500", limit=10, latest_only=True)
        texts = self._texts(r)
        self.assertEqual(len(texts), 1, f"got {texts}")
        self.assertIn("again", texts[0])

    def test_distinct_facts_are_still_not_collapsed(self) -> None:
        self._two(
            "the api returns 500 on staging",
            "the api returns 500 on production",
        )
        r = self.store.recall("api returns 500", limit=10, latest_only=True)
        self.assertEqual(len(self._texts(r)), 2, f"got {self._texts(r)}")

    def test_same_claim_with_the_same_operator_still_collapses(self) -> None:
        """The veto only blocks *different* claims, not every operator."""
        self._two(
            "retries > 0 means the request failed",
            "retries > 0 means the request failed again",
        )
        r = self.store.recall("retries request failed", limit=10, latest_only=True)
        texts = self._texts(r)
        self.assertEqual(len(texts), 1, f"got {texts}")
        self.assertIn("again", texts[0])

    def test_default_recall_is_unchanged(self) -> None:
        """``latest_only`` off keeps the legacy "everything" payload."""
        self._two(
            "retries > 0 means the request failed",
            "retries < 0 means the request failed",
        )
        r = self.store.recall("retries request failed", limit=10)
        self.assertEqual(len(self._texts(r)), 2)

    # --- the write side -----------------------------------------------

    def test_dream_does_not_supersede_opposite_facts(self) -> None:
        """The dream pass must not hide the losing claim either."""
        self.store.upsert_memory(
            kind="fact", text="retries > 0 means the request failed",
            agent_id="c", user_id="u",
        )
        self.store.upsert_memory(
            kind="fact", text="retries < 0 means the request failed",
            agent_id="c", user_id="u",
        )
        report = dream(self.store, apply=True)
        self.assertEqual(report.superseded, 0, "opposite facts were merged")
        self.assertEqual(len(self.store.list_superseded()), 0)

    def test_dream_still_supersedes_real_near_duplicates(self) -> None:
        self.store.upsert_memory(
            kind="fact", text="the api returns 500 on every request",
            agent_id="c", user_id="u",
        )
        self.store.upsert_memory(
            kind="fact", text="the api returns 500 on every request!",
            agent_id="c", user_id="u",
        )
        report = dream(self.store, apply=True)
        self.assertEqual(report.superseded, 1)


class IdentityModuleTests(unittest.TestCase):
    """Unit tests for the shared identity vocabulary."""

    def test_comparison_operators_are_normalised(self) -> None:
        self.assertEqual(comparison_operators("a >= b"), (">=",))
        self.assertEqual(comparison_operators("a <= b"), ("<=",))
        self.assertEqual(comparison_operators("a == b"), ("=",))
        self.assertEqual(comparison_operators("a <> b"), ("!=",))
        self.assertEqual(comparison_operators("a = b"), ("=",))
        self.assertEqual(comparison_operators("a < b"), ("<",))
        self.assertEqual(comparison_operators("a > b"), (">",))
        self.assertEqual(comparison_operators("no operators here"), ())

    def test_numeric_literals_are_normalised(self) -> None:
        self.assertEqual(numeric_literals("5 and 5.0"), ("5", "5"))
        self.assertEqual(numeric_literals("007"), ("7",))
        self.assertEqual(numeric_literals("1.5"), ("1.5",))
        self.assertEqual(numeric_literals("none"), ())

    def test_claim_signature_separates_opposite_claims(self) -> None:
        self.assertNotEqual(
            claim_signature("retries > 0 failed"),
            claim_signature("retries < 0 failed"),
        )
        self.assertNotEqual(
            claim_signature("retries > 0 failed"),
            claim_signature("retries > 5 failed"),
        )
        self.assertEqual(
            claim_signature("retries > 0 failed"),
            claim_signature("retries > 0 failed again"),
        )

    def test_identity_tokens_keep_the_operators(self) -> None:
        tokens = identity_tokens("retries > 0", ["retries"])
        self.assertIn(">", tokens)
        self.assertIn("retries", tokens)


if __name__ == "__main__":
    unittest.main()
