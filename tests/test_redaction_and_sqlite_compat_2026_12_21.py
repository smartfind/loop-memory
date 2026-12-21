"""A public route must not carry the account name, and the store must
open on every SQLite (audit 2026-12-15, loop-memory 0.4.27).

Three defects, all reproduced before the fix:

**A. The public routes carried the store's absolute path.**
``GET /api/stats`` returned ``path`` and ``GET /api/diag`` returned
``db_path`` + ``cli_path`` -- ``/Users/<name>/.loop_memory/
loop_memory.db`` -- and **both routes are public**: no bearer token
is needed.  An absolute path carries the account name and the layout
of the home directory, and the dashboard's own tooltip showed the
full path even though the JavaScript redacted it for display (with a
macOS-only regex, so a Linux path was never redacted at all).

**B. The access log wrote the user's own words to disk.** Uvicorn
records the whole request line, query string included::

    INFO: 127.0.0.1:57624 - "GET /api/recall?q=my private password
    HTTP/1.1" 200 OK

so every question the user asked the store -- and every substring
they searched their own memories for -- was written to the server log
in cleartext, in a plain file in ``/tmp``.

**C. The store could not open on an older SQLite.** The FTS5 mirror
is built with the ``trigram`` tokenizer, which arrived in SQLite 3.34
(2020-12-01).  macOS 10.15 ships SQLite 3.28, macOS 11 ships 3.32,
Debian 10 ships 3.31 -- and ``CREATE VIRTUAL TABLE ...
tokenize='trigram'`` fails there with *no such tokenizer*, taking the
whole store down with it, because the schema runs before anything
else.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from loop_memory import doctor
from loop_memory.serve.app import create_app
from loop_memory.storage import sqlite_store as store_mod
from loop_memory.storage.sqlite_store import MemoryStore

# The helpers and the log formatter are new in 0.4.27.  They are
# imported defensively so that the *behavioural* cases below still
# run -- and fail -- against an older checkout instead of erroring out
# on the import.
try:  # pragma: no cover - the module is new in 0.4.27
    from loop_memory.security.redaction import (
        redact_home, redact_path, redact_query,
    )
except ImportError:  # pragma: no cover
    redact_home = redact_path = redact_query = None

try:  # pragma: no cover - the helper is new in 0.4.27
    from loop_memory.serve.app import _redacted_log_config
except ImportError:  # pragma: no cover
    _redacted_log_config = None

try:  # pragma: no cover - the helper is new in 0.4.27
    from loop_memory.storage.sqlite_store import fts5_tokenizer
except ImportError:  # pragma: no cover
    fts5_tokenizer = None


@unittest.skipIf(redact_home is None, "the redaction module is new in 0.4.27")
class RedactionHelperTests(unittest.TestCase):
    def test_the_home_directory_becomes_a_tilde(self) -> None:
        home = os.path.expanduser("~")
        self.assertEqual(
            redact_home(os.path.join(home, ".loop_memory", "loop_memory.db")),
            "~/.loop_memory/loop_memory.db",
        )

    def test_a_path_outside_the_home_is_unchanged(self) -> None:
        self.assertEqual(redact_home("/opt/loop-memory/db.sqlite"),
                         "/opt/loop-memory/db.sqlite")

    def test_an_empty_path_stays_empty(self) -> None:
        self.assertEqual(redact_home(""), "")
        self.assertEqual(redact_home(None), "")

    def test_the_user_temp_root_is_redacted_too(self) -> None:
        tmp = tempfile.gettempdir()
        self.assertEqual(
            redact_path(os.path.join(tmp, "abc", "db.sqlite")),
            "<tmp>/abc/db.sqlite",
        )

    def test_the_query_values_are_dropped_and_the_names_kept(self) -> None:
        self.assertEqual(
            redact_query("/api/recall?q=my private password&limit=8"),
            "/api/recall?q=<redacted>&limit=<redacted>",
        )

    def test_a_path_without_a_query_is_untouched(self) -> None:
        self.assertEqual(redact_query("/api/stats"), "/api/stats")
        self.assertEqual(redact_query(""), "")


class PublicRouteRedactionTests(unittest.TestCase):
    """Defect A -- the public routes must not carry the account name."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-redact-")
        # A store that lives "under the home directory" of the test.
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home, exist_ok=True)
        self.store = MemoryStore(os.path.join(self.home, "loop_memory.db"))
        self.client = TestClient(create_app(self.store))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_stats_route_redacts_the_path(self) -> None:
        with mock.patch("os.path.expanduser", return_value=self.home):
            body = self.client.get("/api/stats").json()
        self.assertEqual(body["path"], "~/loop_memory.db")

    def test_the_diag_route_redacts_the_paths(self) -> None:
        body = self.client.get("/api/diag").json()
        self.assertTrue(body["db_path"].startswith("~"), body["db_path"])
        self.assertNotIn(os.path.expanduser("~"), body["db_path"])

    def test_the_diag_route_redacts_the_client_config_paths(self) -> None:
        """The client-discovery block reports where the configs live."""
        body = self.client.get("/api/diag").json()
        home = os.path.expanduser("~")
        for name, info in body["clients"].items():
            for key, value in info.items():
                if not isinstance(value, str) or "/" not in value:
                    continue
                with self.subTest(client=name, key=key):
                    self.assertFalse(value.startswith(home),
                                     f"{name}.{key} leaked the home directory")

    def test_no_public_route_carries_the_home_directory(self) -> None:
        """The whole public surface, one request each."""
        public = [
            "/api/stats", "/api/diag", "/api/sessions",
            "/api/sessions/counts", "/api/recall", "/api/memories",
            "/api/wiki", "/api/graph", "/api/pipeline",
            "/api/weekly-report", "/api/llm-audit", "/api/source-health",
            "/api/write-guard", "/api/insights", "/api/healthz",
            "/api/readyz", "/api/install-hooks",
        ]
        home = os.path.expanduser("~")
        for path in public:
            with self.subTest(path=path):
                r = self.client.get(path)
                self.assertNotIn(home, r.text,
                                 f"{path} leaked the home directory")

    def test_the_store_reports_a_redacted_path(self) -> None:
        with mock.patch("os.path.expanduser", return_value=self.home):
            self.assertEqual(self.store.stats()["path"], "~/loop_memory.db")


@unittest.skipIf(_redacted_log_config is None,
                 "the redacting access formatter is new in 0.4.27")
class AccessLogRedactionTests(unittest.TestCase):
    """Defect B -- the user's query must not reach the log."""

    def _format(self, path: str) -> str:
        cfg = _redacted_log_config()
        fmt = cfg["formatters"]["access"]["()"](
            '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'
        )
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, "x", 1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:57624", "GET", path, "1.1", 200), None,
        )
        return fmt.format(record)

    def test_the_query_values_are_not_in_the_log_line(self) -> None:
        line = self._format("/api/recall?q=my private password&limit=8")
        self.assertNotIn("private", line)
        self.assertNotIn("password", line)
        self.assertIn("q=<redacted>", line)
        self.assertIn("/api/recall", line)

    def test_a_path_without_a_query_is_untouched(self) -> None:
        line = self._format("/api/stats")
        self.assertIn('"GET /api/stats HTTP/1.1"', line)

    def test_the_parameter_names_survive(self) -> None:
        """A log that says nothing about the request is hard to read."""
        line = self._format("/api/memories?source=codex&limit=10")
        self.assertIn("source=<redacted>", line)
        self.assertIn("limit=<redacted>", line)


class SqliteCompatibilityTests(unittest.TestCase):
    """Defect C -- the store opens on an older SQLite.

    The old SQLite is simulated by patching the **version** the
    library reports, not by patching a helper of ours: that way the
    case pins the *behaviour* (the store opens, and the mirror falls
    back) rather than the shape of the fix.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-sqlite-")
        self.db = os.path.join(self.tmp, "compat.db")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _old_sqlite():
        """Pretend this is SQLite 3.32 (macOS 11, Debian 10)."""
        return mock.patch("sqlite3.sqlite_version_info", (3, 32, 0))

    def test_the_tokenizer_is_chosen_at_execution_time(self) -> None:
        """The constant stays a valid DDL; the DDL is adapted on the way in."""
        self.assertIn("tokenize = 'trigram'", store_mod.SCHEMA)
        sql = MemoryStore._schema_sql()
        self.assertIn(f"tokenize = '{fts5_tokenizer()}'", sql)

    def test_the_schema_constant_is_still_executable(self) -> None:
        """A tool that runs the constant directly must not break."""
        import sqlite3
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(store_mod.SCHEMA)
        finally:
            conn.close()

    def test_the_tokenizer_follows_the_sqlite_version(self) -> None:
        if fts5_tokenizer is None:
            self.skipTest("the tokenizer helper is new in 0.4.27")
        self.assertEqual(
            fts5_tokenizer(),
            "trigram" if sqlite3.sqlite_version_info >= (3, 34, 0) else "unicode61",
        )
        with self._old_sqlite():
            self.assertEqual(fts5_tokenizer(), "unicode61")

    def test_the_store_opens_without_the_trigram_tokenizer(self) -> None:
        """On SQLite 3.32 the mirror falls back and the store opens."""
        with self._old_sqlite():
            store = MemoryStore(self.db)
            store.upsert_memory(
                id="m1", kind="fact", text="the deploy pipeline runs on github actions",
            )
            with sqlite3.connect(self.db) as c:
                sql = c.execute(
                    "SELECT sql FROM sqlite_master WHERE name='memories_fts'"
                ).fetchone()[0]
            self.assertIn("unicode61", sql)
            self.assertNotIn("trigram", sql)
            # The store still works.
            r = store.recall("deploy pipeline", limit=5)
            self.assertEqual(len(r["memories"]), 1)

    def test_the_mirror_is_not_rebuilt_on_every_open(self) -> None:
        """A fallback build must not rebuild the mirror on every open."""
        with self._old_sqlite():
            MemoryStore(self.db).upsert_memory(
                id="m1", kind="fact", text="a fact worth keeping",
            )
            with sqlite3.connect(self.db) as c:
                before = c.execute(
                    "SELECT COUNT(*) FROM memories_fts"
                ).fetchone()[0]
            MemoryStore(self.db)  # reopen
            with sqlite3.connect(self.db) as c:
                after = c.execute(
                    "SELECT COUNT(*) FROM memories_fts"
                ).fetchone()[0]
            self.assertEqual(before, after)

    def test_the_fallback_is_recorded(self) -> None:
        with self._old_sqlite():
            MemoryStore(self.db)
        with sqlite3.connect(self.db) as c:
            row = c.execute(
                "SELECT v FROM schema_meta WHERE k='fts5_tokenizer'"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "unicode61")


class RecallLimitTests(unittest.TestCase):
    """A public read route is bounded, and says what it applied."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-limit-")
        self.store = MemoryStore(os.path.join(self.tmp, "limit.db"))
        self.client = TestClient(create_app(self.store))
        for i in range(3):
            self.store.upsert_memory(
                id=f"m-{i}", kind="fact",
                text="the deploy pipeline runs on github actions",
            )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_legacy_recall_route_is_bounded(self) -> None:
        r = self.client.get("/api/recall?query=deploy&limit=100000")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["applied_limit"], 500)

    def test_the_v1_recall_route_is_bounded(self) -> None:
        r = self.client.get("/api/v1/recall?q=deploy&limit=100000")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["applied_limit"], 500)

    def test_a_normal_limit_is_reported_as_is(self) -> None:
        r = self.client.get("/api/recall?query=deploy&limit=7")
        self.assertEqual(r.json()["applied_limit"], 7)

    def test_a_negative_limit_is_clamped_to_one(self) -> None:
        r = self.client.get("/api/recall?query=deploy&limit=-1")
        self.assertEqual(r.json()["applied_limit"], 1)
        self.assertLessEqual(len(r.json()["memories"]), 1)

    def test_the_default_limit_is_unchanged(self) -> None:
        r = self.client.get("/api/recall?query=deploy")
        self.assertEqual(r.json()["applied_limit"], 10)


class DoctorSearchTokenizerTests(unittest.TestCase):
    """The fallback has to be *visible*, not silent."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="loop-mem-doctor-")
        self.store = MemoryStore(os.path.join(self.tmp, "doctor.db"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_healthy_store_reports_ok(self) -> None:
        if not hasattr(doctor, "_check_search_tokenizer"):
            self.skipTest("the search_tokenizer check is new in 0.4.27")
        check = doctor._check_search_tokenizer(self.store)
        self.assertEqual(check.status, doctor.STATUS_OK)
        self.assertIn(fts5_tokenizer(), check.message)

    def test_a_downgraded_mirror_is_reported(self) -> None:
        """A mirror this build cannot serve is a warning, not silence."""
        if not hasattr(doctor, "_check_search_tokenizer"):
            self.skipTest("the search_tokenizer check is new in 0.4.27")
        with sqlite3.connect(self.store.path) as c:
            c.execute("DROP TABLE memories_fts")
            # A legacy ``unicode61`` mirror on a build that has
            # ``trigram`` -- the shape the one-shot migration exists for.
            c.execute(
                "CREATE VIRTUAL TABLE memories_fts USING fts5("
                "text, tags, source, tokenize = 'unicode61')"
            )
        with mock.patch.object(store_mod, "fts5_tokenizer", return_value="trigram"):
            check = doctor._check_search_tokenizer(self.store)
        self.assertEqual(check.status, doctor.STATUS_WARN)
        self.assertTrue(check.fix_hint)

    def test_a_store_without_a_mirror_is_only_info(self) -> None:
        if not hasattr(doctor, "_check_search_tokenizer"):
            self.skipTest("the search_tokenizer check is new in 0.4.27")
        with sqlite3.connect(self.store.path) as c:
            c.execute("DROP TABLE memories_fts")
        check = doctor._check_search_tokenizer(self.store)
        self.assertEqual(check.status, doctor.STATUS_INFO)


if __name__ == "__main__":
    unittest.main()
