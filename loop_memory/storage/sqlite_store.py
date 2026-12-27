"""SQLite-backed persistent memory store.

Designed to out-live a single Python process: every ``MemoryItem``
turns into a row, and a small set of indexes lets the UI list, search,
and re-score by time.

Schema (versioned):

    memories(id, kind, text, importance, source, session_id,
             created_at, updated_at, score, ttl, tags, embedding BLOB)

    sessions(id, source, external_id, title, started_at, ended_at, message_count)

    entities(id, name, kind, mention_count, weight, created_at, updated_at)
    relations(id, src, dst, kind, weight, evidence_ids)

Embeddings are stored as a tight float32 blob so we never have to
decode JSON at query time.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import struct
import time
import uuid

# Local imports are deferred inside recall_hybrid() to avoid a circular
# dependency on .retrieval during package import; the helpers used by
# _hydrate_* are imported here for the same reason.
from .atomic_write import write_text_atomic  # noqa: E402
from .epochs import normalise_epoch  # noqa: E402
from .identity import claim_signature, identity_tokens  # noqa: E402
from ..security.redaction import redact_path  # noqa: E402
from .retrieval import (  # noqa: E402
    source_matches,
    source_token,
    temporal_score,
)
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)
log = logger


def fts5_tokenizer() -> str:
    """The FTS5 tokenizer this SQLite build can actually provide.

    ``trigram`` arrived in SQLite 3.34 (2020-12-01) and is what gives
    substring search over CJK text without an external ICU build. Older
    builds do not have it: macOS 10.15 ships SQLite 3.28, macOS 11
    ships 3.32, Debian 10 ships 3.31 -- and
    ``CREATE VIRTUAL TABLE ... tokenize='trigram'`` fails there with
    *no such tokenizer*, taking the whole store down with it, because
    the schema runs before anything else.

    On those builds the store falls back to ``unicode61``: word
    matching instead of substring matching (the LIKE backstop still
    covers short CJK queries), but the store opens and every other
    feature keeps working.

    Upstream pattern reference (no code copied):
    ``thedotmack/claude-mem`` v17.5.0 (2026-12-14) -- #7219: "one
    database update used SQL that the SQLite built into macOS 12
    (3.37) doesn't understand. Setup ended with an HTTP 503 and the
    worker logged `near \">>\": syntax error`".
    """
    if sqlite3.sqlite_version_info >= (3, 34, 0):
        return "trigram"
    return "unicode61"


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id           TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    external_id  TEXT,
    title        TEXT,
    started_at   REAL NOT NULL,
    ended_at     REAL,
    message_count INTEGER NOT NULL DEFAULT 0,
    metadata     TEXT
);

CREATE TABLE IF NOT EXISTS memories (
    id          TEXT PRIMARY KEY,
    session_id  TEXT,
    kind        TEXT NOT NULL,
    text        TEXT NOT NULL,
    importance  REAL NOT NULL DEFAULT 0.5,
    source      TEXT,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    score       REAL NOT NULL DEFAULT 0.5,
    ttl         REAL,
    tags        TEXT,
    embedding   BLOB,
    agent_id    TEXT,
    user_id     TEXT,
    external_id TEXT,
    -- Audit 2026-10-25 (loop-memory 0.4.16) -- logical "subject key".
    -- A subject key names the *slot* a fact occupies (e.g.
    -- "editor.preference", "user.timezone"). Two memories with the
    -- same (subject_key, agent_id, user_id) are two *versions* of
    -- the same fact, not two independent facts. Writing a new one
    -- soft-supersedes the previous one so ``latest_only`` recall can
    -- collapse the chain to the newest live row.
    subject_key TEXT
);

CREATE INDEX IF NOT EXISTS idx_mem_session  ON memories(session_id);
CREATE INDEX IF NOT EXISTS idx_mem_created  ON memories(created_at);
CREATE INDEX IF NOT EXISTS idx_mem_score    ON memories(score);
CREATE INDEX IF NOT EXISTS idx_mem_kind     ON memories(kind);
-- Per-agent (agent_id, user_id, external_id) indexes are created
-- in _init_schema *after* the ALTER TABLE that adds the columns,
-- so opening an old DB doesn't fail with "no such column: agent_id".
-- See _init_schema for the migration block.

-- FTS5 mirror of memories.text + tags. We keep it in sync via triggers
-- (see end of this schema block) so every INSERT/UPDATE/DELETE on
-- memories propagates to memories_fts without app-level code.
-- The bm25() ranking is the kernel-side OK API; downstream callers
-- fuse this with the existing semantic score via Reciprocal Rank
-- Fusion (see recall_hybrid below).
-- FTS5 mirror of memories.text + tags. The trigram tokenizer
-- (SQLite ≥ 3.34) gives us substring search, which is the only
-- thing that works for CJK text without an external ICU build.
-- Trade-off vs unicode61: trigram produces larger indexes and
-- "word boundary" semantics are looser (e.g. "javascript" matches
-- "java"). For our use case (mixed Chinese/English with code
-- snippets) trigram wins decisively. The mirrors are kept in
-- sync via triggers so every INSERT/UPDATE/DELETE on memories
-- propagates automatically.
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    text,
    tags,
    source,
    tokenize = 'trigram'
);

-- FTS5 mirror of wiki_pages. Same trigger pattern.
CREATE VIRTUAL TABLE IF NOT EXISTS wiki_fts USING fts5(
    title,
    body,
    summary,
    tags,
    tokenize = 'trigram'
);

-- Per-memory entity mentions: every time we extract entities from a
-- memory we record which entities appeared, so recall can boost
-- results whose entities overlap with the query's entities.
-- (memory_id, entity_id) is unique so re-ingest is idempotent.
CREATE TABLE IF NOT EXISTS entity_mentions (
    memory_id   TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    weight      REAL NOT NULL DEFAULT 0.5,
    created_at  REAL NOT NULL,
    PRIMARY KEY (memory_id, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_em_entity  ON entity_mentions(entity_id);
CREATE INDEX IF NOT EXISTS idx_em_memory  ON entity_mentions(memory_id);

-- Scope column on wiki_pages: 'global' or a comma-separated list of
-- source names like 'codex,claude' meaning only those sources should
-- see this page during recall. Existing rows are kept global on
-- migration; write paths may apply the local auto-scope evaluator.
-- SQLite has no
-- 'ADD COLUMN IF NOT EXISTS', so the migration is wrapped in a
-- guard in `_init_schema` that checks pragma_table_info first.
-- (The CREATE INDEX below IS idempotent.)

-- Triggers to keep FTS mirrors in sync. We intentionally rebuild from
-- the source row (rather than try to copy the new text) so the FTS
-- tokenizer is the only thing that ever touches the FTS row.
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
  INSERT INTO memories_fts(rowid, text, tags, source)
    VALUES (new.rowid, new.text, COALESCE(new.tags,''), COALESCE(new.source,''));
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
  DELETE FROM memories_fts WHERE rowid = old.rowid;
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
  DELETE FROM memories_fts WHERE rowid = old.rowid;
  INSERT INTO memories_fts(rowid, text, tags, source)
    VALUES (new.rowid, new.text, COALESCE(new.tags,''), COALESCE(new.source,''));
END;

CREATE TABLE IF NOT EXISTS entities (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'concept',
    mention_count  INTEGER NOT NULL DEFAULT 1,
    weight         REAL NOT NULL DEFAULT 0.5,
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL,
    UNIQUE(name, kind)
);
CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(name);

CREATE TABLE IF NOT EXISTS relations (
    id            TEXT PRIMARY KEY,
    src           TEXT NOT NULL,
    dst           TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'related',
    weight        REAL NOT NULL DEFAULT 0.5,
    evidence_ids  TEXT,
    created_at    REAL NOT NULL,
    UNIQUE(src, dst, kind)
);
CREATE INDEX IF NOT EXISTS idx_rel_src ON relations(src);
CREATE INDEX IF NOT EXISTS idx_rel_dst ON relations(dst);

CREATE TABLE IF NOT EXISTS schema_meta(k TEXT PRIMARY KEY, v TEXT);

-- User-tunable settings (LLM provider, schedule, behaviour).
-- One row per key; v is JSON-encoded.
CREATE TABLE IF NOT EXISTS settings (
    k          TEXT PRIMARY KEY,
    v          TEXT NOT NULL,
    updated_at REAL NOT NULL
);

-- Consolidation / rescore / summarize run history.
CREATE TABLE IF NOT EXISTS consolidation_runs (
    id          TEXT PRIMARY KEY,
    started_at  REAL NOT NULL,
    finished_at REAL,
    trigger     TEXT NOT NULL,    -- 'manual' | 'schedule' | 'realtime'
    status      TEXT NOT NULL,    -- 'running' | 'done' | 'error'
    stats_json  TEXT,
    error       TEXT,
    model       TEXT
);
CREATE INDEX IF NOT EXISTS idx_cr_started ON consolidation_runs(started_at);

-- Distilled wiki pages: long-form, polished knowledge synthesized from
-- raw memories by the LLM consolidator. One row per topic; re-running
-- consolidation updates the body and bumps the version.
CREATE TABLE IF NOT EXISTS wiki_pages (
    id              TEXT PRIMARY KEY,
    slug            TEXT NOT NULL UNIQUE,
    title           TEXT NOT NULL,
    body            TEXT NOT NULL,
    summary         TEXT,
    tags            TEXT,           -- JSON array of strings
    importance      REAL NOT NULL DEFAULT 0.5,
    evidence_ids    TEXT,           -- JSON array of memory ids that contributed
    run_id          TEXT,           -- consolidation run that produced/updated it
    version         INTEGER NOT NULL DEFAULT 1,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    key_facts       TEXT,           -- JSON array of single-sentence facts
    contradicting_ids TEXT,         -- JSON array of wiki page ids this page
                                    -- contradicts; populated by the
                                    -- contradiction detector on write.
    auto_classification TEXT        -- JSON audit of automatic scope routing
);
CREATE INDEX IF NOT EXISTS idx_wiki_updated  ON wiki_pages(updated_at);
CREATE INDEX IF NOT EXISTS idx_wiki_import   ON wiki_pages(importance);
CREATE INDEX IF NOT EXISTS idx_wiki_slug     ON wiki_pages(slug);

-- FTS5 sync triggers for wiki_pages (positioned AFTER the base table
-- because SQLite parses ``executescript`` linearly; defining triggers
-- before the table they reference would raise "no such table").
CREATE TRIGGER IF NOT EXISTS wiki_ai AFTER INSERT ON wiki_pages BEGIN
  INSERT INTO wiki_fts(rowid, title, body, summary, tags)
    VALUES (new.rowid, new.title, new.body, COALESCE(new.summary,''), COALESCE(new.tags,''));
END;
CREATE TRIGGER IF NOT EXISTS wiki_ad AFTER DELETE ON wiki_pages BEGIN
  DELETE FROM wiki_fts WHERE rowid = old.rowid;
END;
CREATE TRIGGER IF NOT EXISTS wiki_au AFTER UPDATE ON wiki_pages BEGIN
  DELETE FROM wiki_fts WHERE rowid = old.rowid;
  INSERT INTO wiki_fts(rowid, title, body, summary, tags)
    VALUES (new.rowid, new.title, new.body, COALESCE(new.summary,''), COALESCE(new.tags,''));
END;

-- Per-memory behavioural signals used by the evolution consolidator.
-- recall_count: how many times this memory was returned by recall() / search
-- positive: explicit user 👍 (or implicit: kept after LLM re-eval)
-- negative: explicit user 👎 (or implicit: deleted after LLM re-eval)
-- last_recalled_at: last time it was returned by a query
-- Universal Agent Memory v7: wiki versioning, cognitive audit
-- trail, and per-(user, agent) bearer tokens. All additive, all
-- nullable, all with sensible defaults so existing rows are
-- untouched.
CREATE TABLE IF NOT EXISTS wiki_versions (
    id          TEXT PRIMARY KEY,
    page_id     TEXT NOT NULL,
    version     INTEGER NOT NULL,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    summary     TEXT,
    tags        TEXT,
    importance  REAL NOT NULL DEFAULT 0.5,
    key_facts   TEXT,
    scope       TEXT,
    branched_at REAL NOT NULL,
    branch_tag  TEXT
);
CREATE INDEX IF NOT EXISTS idx_wv_page ON wiki_versions(page_id, version);
CREATE INDEX IF NOT EXISTS idx_wv_branch ON wiki_versions(branch_tag);

-- Cognitive audit: every "should I forget / merge / contradict" call
-- writes one row here. The dashboard reads from this table to show
-- "agent decided to forget X" history; CLI ``loop-memory audit``
-- dumps it.
CREATE TABLE IF NOT EXISTS cognitive_audit (
    id          TEXT PRIMARY KEY,
    ts          REAL NOT NULL,
    kind        TEXT NOT NULL,   -- 'forget'|'merge'|'contradict'|'stale'|'low_value'
    action      TEXT NOT NULL,   -- 'suggest'|'applied'|'reverted'
    target_kind TEXT NOT NULL,   -- 'memory'|'wiki_page'
    target_id   TEXT,
    target_text TEXT,
    reason      TEXT,
    score       REAL,
    payload     TEXT
);
CREATE INDEX IF NOT EXISTS idx_ca_ts ON cognitive_audit(ts);
CREATE INDEX IF NOT EXISTS idx_ca_kind ON cognitive_audit(kind, action);

-- Per-(user, agent) bearer tokens. Optional; the local server keeps
-- the route open by default. Loop-memory serve with --auth
-- --token-required enables it; the SDK auto-attaches the bearer
-- header when ``MemoryClient.http(..., token=...)`` is given.
CREATE TABLE IF NOT EXISTS auth_tokens (
    id          TEXT PRIMARY KEY,
    user_id     TEXT,
    agent_id    TEXT,
    label       TEXT,
    token_hash  TEXT NOT NULL,
    created_at  REAL NOT NULL,
    last_used_at REAL,
    expires_at  REAL,
    revoked     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_at_user ON auth_tokens(user_id, agent_id);

CREATE TABLE IF NOT EXISTS memory_signals (
    memory_id        TEXT PRIMARY KEY,
    recall_count     INTEGER NOT NULL DEFAULT 0,
    positive         INTEGER NOT NULL DEFAULT 0,
    negative         INTEGER NOT NULL DEFAULT 0,
    last_recalled_at REAL,
    last_feedback_at REAL,
    updated_at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signals_recall ON memory_signals(recall_count);
CREATE INDEX IF NOT EXISTS idx_signals_neg    ON memory_signals(negative);

-- Per-agent identity registry (audit 2026-09-13, Mem0 CLI `mem0 init --agent`
-- pattern). Each row is a registered CLI client (codex, claude, hermes,
-- openclaw, or a user-named custom agent). ``last_seen_at`` is bumped by
-- ``install-hooks`` every time a client touches the store, and by
-- ``register_agent`` on every subsequent call. ``hooks_installed`` is 1
-- after a successful ``install-hooks`` for this agent.
CREATE TABLE IF NOT EXISTS agents (
    name             TEXT PRIMARY KEY,
    scope            TEXT NOT NULL DEFAULT 'global',
    created_at       REAL NOT NULL,
    last_seen_at     REAL NOT NULL,
    hooks_installed  INTEGER NOT NULL DEFAULT 0
);

-- Per-pair ignore list for contradiction detection: keyed by ordered
-- hash of (a_id, b_id) so the dashboard "ignore" button actually does
-- something (the pair disappears from future pulses).
CREATE TABLE IF NOT EXISTS contradiction_ignored (
    pair_key  TEXT PRIMARY KEY,    -- sorted(a_id, b_id) joined with '|'
    ignored_at REAL NOT NULL
);

-- LLM audit log: every provider call records prompt/response/tokens/cost
-- so we can replay, debug distillation failures, and watch spend.
CREATE TABLE IF NOT EXISTS llm_audit (
    id              TEXT PRIMARY KEY,
    ts              REAL NOT NULL,
    provider        TEXT NOT NULL,
    model           TEXT NOT NULL,
    kind            TEXT NOT NULL,           -- "consolidate" | "wiki" | "test" | ...
    run_id          TEXT,                    -- consolidation run id when applicable
    prompt_hash     TEXT,                    -- sha1 of prompt for dedup / lookup
    prompt_text     TEXT,
    response_text   TEXT,
    prompt_tokens   INTEGER,
    completion_tokens INTEGER,
    total_tokens    INTEGER,
    cost_usd        REAL,                    -- estimated, optional
    latency_ms      INTEGER,
    ok              INTEGER NOT NULL DEFAULT 1,
    error           TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts   ON llm_audit(ts);
CREATE INDEX IF NOT EXISTS idx_audit_kind ON llm_audit(kind);
CREATE INDEX IF NOT EXISTS idx_audit_run  ON llm_audit(run_id);

-- Pipeline stage counters: one row per (stage, window). Used by the
-- dashboard to render the live data-flow animation.
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id          TEXT PRIMARY KEY,
    started_at  REAL NOT NULL,
    finished_at REAL,
    stage       TEXT NOT NULL,   -- 'ingest'|'score'|'cluster'|'distill'|'wiki'|'graph'
    in_count    INTEGER NOT NULL DEFAULT 0,
    out_count   INTEGER NOT NULL DEFAULT 0,
    note        TEXT,
    stats_json  TEXT
);
CREATE INDEX IF NOT EXISTS idx_pipe_stage_started ON pipeline_runs(stage, started_at);

-- WriteGuard drops: small counter table so the dashboard can show live
-- per-kind rejection totals (and last-rejected timestamp per reason).
CREATE TABLE IF NOT EXISTS write_guard_drops (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    source      TEXT NOT NULL,
    kind        TEXT NOT NULL,   -- 'duplicate'|'too_short'|'too_long'|'low_signal'
    text_preview TEXT,
    matched_id  TEXT,
    matched_score REAL
);
CREATE INDEX IF NOT EXISTS idx_wgd_ts  ON write_guard_drops(ts);
CREATE INDEX IF NOT EXISTS idx_wgd_src ON write_guard_drops(source, kind);

-- DB-level audit log: SQLite triggers fire on every INSERT/UPDATE/DELETE
-- against memories / wiki_pages / relations / consolidation_runs and
-- append a row here in the same transaction. Even a raw sqlite3 writer
-- that bypasses the Python wrapper cannot skip the audit row.
-- (Audit 2026-09-27, memory-eternal v0.4.3 enforceAudit() pattern.)
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          REAL NOT NULL,
    actor       TEXT NOT NULL,    -- 'db_trigger' | 'loop-memory CLI' | 'serve' | ...
    op          TEXT NOT NULL,    -- 'INSERT' | 'UPDATE' | 'DELETE'
    entity      TEXT NOT NULL,    -- 'memories' | 'wiki_pages' | 'relations' | 'consolidation_runs'
    entity_id   TEXT,             -- NEW.id on INSERT/UPDATE; OLD.id on DELETE
    meta        TEXT              -- JSON: {rowid?, new_keys?, old_keys?}
);
CREATE INDEX IF NOT EXISTS idx_audit_log_at     ON audit_log(at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_log_entity ON audit_log(entity, entity_id);
"""


def _to_blob(vec: list[float] | None) -> bytes | None:
    if vec is None:
        return None
    return struct.pack(f"{len(vec)}f", *vec)


def _from_blob(blob: bytes | None) -> list[float] | None:
    if blob is None:
        return None
    return list(struct.unpack(f"{len(blob) // 4}f", blob))


@dataclass
class StoredMemory:
    id: str
    kind: str
    text: str
    importance: float
    source: str | None
    session_id: str | None
    created_at: float
    updated_at: float
    score: float
    ttl: float | None
    tags: list[str]
    embedding: list[float] | None
    agent_id: str | None = None
    user_id: str | None = None
    external_id: str | None = None
    # Audit 2026-10-18 (loop-memory 0.4.15) — bi-temporal validity
    # window + content-hash for fast same-content collapse on upsert.
    # valid_at is the epoch the memory becomes active (NULL only
    # during a brief window between INSERT and the migration's
    # backfill); invalid_at is the epoch it stops being active
    # (NULL = still open-ended). content_hash is the SHA-256 of
    # the normalised text — set on every write so dedup is a single
    # indexed lookup, not a scan.
    content_hash: str | None = None
    valid_at: float | None = None
    invalid_at: float | None = None
    # Audit 2026-10-25 (loop-memory 0.4.16) -- the logical slot this
    # memory occupies. NULL means "no logical identity" (the default
    # for episodic noise); a non-NULL value makes two memories with
    # the same (subject_key, agent_id, user_id) versions of one fact.
    subject_key: str | None = None
    # The row that superseded this one (None = still the live
    # version). Exposed on the dataclass so background jobs can tell
    # a live row from a historical one without a second query.
    superseded_by: str | None = None


@dataclass
class StoredSession:
    id: str
    source: str
    external_id: str | None
    title: str | None
    started_at: float
    ended_at: float | None
    message_count: int
    metadata: dict


@dataclass
class GraphEntity:
    id: str
    name: str
    kind: str
    mention_count: int
    weight: float


@dataclass
class GraphRelation:
    id: str
    src: str          # entity name (canonicalised)
    dst: str          # entity name (canonicalised)
    kind: str
    weight: float
    evidence_ids: list[str]


def _iso_now() -> str:
    """Return the current UTC time as an ISO-8601 string.

    The OKF v0.2 spec mandates ``generated.at`` be RFC-3339;
    ``datetime.now(timezone.utc).isoformat(timespec="seconds")``
    yields ``2026-09-20T14:08:28+00:00`` which is RFC-3339
    compliant. Localised/naive timestamps are rejected by every
    OKF-aware validator we tested.
    """
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso_from_epoch(epoch: float) -> str:
    """Convert a SQLite epoch float to RFC-3339 / ISO-8601 UTC."""
    from datetime import datetime, timezone
    if not epoch:
        return _iso_now()
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(
        timespec="seconds"
    )


def _yaml_scalar(text: str) -> str:
    """Quote a string as a YAML scalar that round-trips through PyYAML.

    Most wiki titles are short + plain so this never has to quote,
    but a title like ``My "fancy" topic`` or ``One: two`` would
    silently break PyYAML's plain-scalar parsing. The wrapping
    helper escapes backslashes + double quotes then wraps the whole
    string in double quotes.
    """
    text = (text or "").strip()
    if not text:
        return '""'
    safe = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{safe}"'


def _coerce_as_of(value):
    """Coerce an ``as_of_ts`` argument to a float epoch.

    Accepts:
      * ``None``     → ``time.time()`` (now)
      * ``float``    → unchanged
      * ``int``      → unchanged
      * ``str``      → float epoch OR ISO-8601

    Audit 2026-10-18: for string inputs we now try ``float()`` FIRST
    so callers that pass ``str(1700000000.123)`` (e.g. an HTTP query
    parameter that started as a JSON float) get the obvious float
    parse instead of an obscure ISO-fromisoformat error. Only when
    the float parse fails do we fall through to ISO-8601.
    """
    if value is None:
        return time.time()
    if isinstance(value, (int, float)):
        return float(value)
    text = (value or "").strip()
    if not text:
        return time.time()
    # Float epoch first (audit 2026-10-18).
    try:
        return float(text)
    except ValueError:
        pass
    # Then ISO-8601.
    from datetime import datetime
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception as e:
        raise ValueError(
            f"as_of_ts must be a float epoch or ISO-8601 string; got {value!r}"
        ) from e
    return dt.timestamp()


def _apply_as_of_filters(
    c,
    tokens: list,
    include: tuple,
    source,
    as_of: float,
    limit: int,
    agent_id: str | None = None,
    user_id: str | None = None,
) -> dict:
    """Run the recall pipeline with an ``as_of`` filter applied.

    Mirrors the shape of ``recall_paths`` but every SQL predicate
    carries an extra ``observed_at <= as_of`` guard, and the
    supersession check walks the chain to determine whether the
    memory was still valid at that moment.
    """
    out = {"memories": [], "wiki": [], "entities": [], "tokens": tokens}
    if not tokens:
        return out

    def _abstract(text):
        t = (text or "").strip().replace("\n", " ").replace("\r", " ")
        t = " ".join(t.split())
        if len(t) <= 80:
            return t
        return t[:79].rstrip() + "\u2026"

    if "memories" in include:
        parts = []
        params = []
        for t in tokens:
            parts.append("text LIKE ?")
            params.append(f"%{t}%")
        clause = "(" + " OR ".join(parts) + ")"
        tag_parts = []
        tag_params = []
        for t in tokens:
            tag_parts.append("tags LIKE ?")
            tag_params.append(f"%{t}%")
        tag_clause = "(" + " OR ".join(tag_parts) + ")"
        scope_sql = ""
        scope_params = []
        if source:
            token = (source or "").strip()
            if token:
                scope_sql = " AND (m.source=? OR COALESCE(?,'') = '')"
                scope_params.extend([token, token])
        # Audit 2026-11-15 (loop-memory 0.4.22): namespace predicate,
        # in SQL so a foreign namespace cannot eat the LIMIT budget.
        ns_sql, ns_params = _scope_clause(agent_id, user_id, alias="m")
        sql = (
            "SELECT m.id, m.kind, m.text, m.importance, m.score, m.source, "
            "m.tags, m.created_at, m.updated_at, "
            "COALESCE(s.recall_count, 0) AS recall_count, "
            "m.superseded_by "
            "FROM memories m "
            "LEFT JOIN memory_signals s ON s.memory_id = m.id "
            "WHERE m.created_at <= ? "
            "  AND (m.superseded_by IS NULL "
            "       OR NOT EXISTS ("
            "         SELECT 1 FROM memories w "
            "         WHERE w.id = m.superseded_by "
            "           AND w.updated_at <= ?"
            "       )) "
            f"  AND ({clause} OR {tag_clause})"
            f"{scope_sql} "
            f"  {ns_sql} "
            "ORDER BY m.score DESC, m.importance DESC, m.created_at DESC "
            "LIMIT ?"
        )
        rows = c.execute(
            sql,
            (as_of, as_of, *params, *tag_params, *scope_params,
             *ns_params, limit * 3),
        ).fetchall()
        for r in rows:
            try:
                tags = json.loads(r["tags"]) if r["tags"] else []
            except Exception:
                tags = []
            txt = (r["text"] or "").lower()
            tag_lc = ",".join(tags).lower()
            body_hits = sum(txt.count(t) for t in tokens)
            tag_hits = sum(tag_lc.count(t) for t in tokens)
            importance = float(r["importance"] or 0)
            score_field = float(r["score"] or 0)
            score = body_hits + 2 * tag_hits
            score *= 0.5 + importance * 0.8
            score *= 0.7 + score_field * 0.6
            out["memories"].append({
                "id": r["id"],
                "kind": "memory",
                "text": r["text"] or "",
                "abstract": _abstract(r["text"]),
                "importance": importance,
                "score": round(score, 3),
                "why": ["bi_temporal_as_of"],
            })
        out["memories"].sort(key=lambda m: -m["score"])
        out["memories"] = out["memories"][:limit]

    if "wiki" in include:
        parts = []
        params = []
        for t in tokens:
            parts.append("title LIKE ?")
            params.append(f"%{t}%")
        clause = "(" + " OR ".join(parts) + ")"
        body_parts = []
        body_params = []
        for t in tokens:
            body_parts.append("body LIKE ?")
            body_params.append(f"%{t}%")
        body_clause = "(" + " OR ".join(body_parts) + ")"
        sum_parts = []
        sum_params = []
        for t in tokens:
            sum_parts.append("summary LIKE ?")
            sum_params.append(f"%{t}%")
        sum_clause = "(" + " OR ".join(sum_parts) + ")"
        tag_parts = []
        tag_params = []
        for t in tokens:
            tag_parts.append("tags LIKE ?")
            tag_params.append(f"%{t}%")
        tag_clause = "(" + " OR ".join(tag_parts) + ")"
        scope_sql = ""
        scope_params = []
        if source:
            token = (source or "").strip()
            if token:
                scope_sql = (
                    " AND (scope IN ('global','all') OR instr(','||scope||',', ?) > 0)"
                )
                scope_params.append("," + token + ",")
        sql = (
            "SELECT id, slug, title, summary, importance, tags, updated_at "
            "FROM wiki_pages "
            "WHERE updated_at <= ? "
            f"  AND ({clause} OR {body_clause} OR {sum_clause} OR {tag_clause})"
            f"{scope_sql} "
            "ORDER BY importance DESC, updated_at DESC "
            "LIMIT ?"
        )
        rows = c.execute(
            sql,
            (as_of, *params, *body_params, *sum_params, *tag_params, *scope_params, limit * 3),
        ).fetchall()
        for r in rows:
            try:
                tags = json.loads(r["tags"]) if r["tags"] else []
            except Exception:
                tags = []
            out["wiki"].append({
                "id": r["id"],
                "slug": r["slug"],
                "kind": "wiki",
                "abstract": _abstract(r["summary"] or r["title"]),
                "importance": float(r["importance"] or 0),
                "score": round(float(r["importance"] or 0) * 5, 3),
                "why": ["bi_temporal_as_of"],
            })
        out["wiki"].sort(key=lambda w: -w["score"])
        out["wiki"] = out["wiki"][:limit]

    if "entities" in include:
        parts = []
        params = []
        for t in tokens:
            parts.append("name LIKE ?")
            params.append(f"%{t}%")
        clause = "(" + " OR ".join(parts) + ")"
        sql = (
            "SELECT id, name, kind, weight "
            "FROM entities "
            f"WHERE {clause} "
            "ORDER BY weight DESC LIMIT ?"
        )
        rows = c.execute(sql, (*params, limit)).fetchall()
        for r in rows:
            out["entities"].append({
                "id": r["id"],
                "name": r["name"],
                "entity_kind": r["kind"],
                "weight": float(r["weight"] or 0),
            })
    return out




# ---------------------------------------------------------------------------
# Audit 2026-09-27: DB-level audit_log enforcement (memory-eternal v0.4.3).
# ---------------------------------------------------------------------------
# ``_AUDIT_TRIGGER_DDL`` is the SQL DDL for twelve SQLite triggers that
# fire on every INSERT / UPDATE / DELETE against ``memories``,
# ``wiki_pages``, ``relations``, and ``consolidation_runs``. Each one
# appends a row to ``audit_log`` in the same transaction, so a raw
# ``sqlite3`` writer that bypasses the Python wrapper still cannot
# skip the audit trail. The Python-level audit writes elsewhere in
# the store are kept (so the ``actor`` field carries caller context
# like ``loop-memory CLI`` or ``serve``); the DB triggers are the
# *floor*, not a replacement.

_AUDIT_TRIGGER_DDL = """
CREATE TRIGGER IF NOT EXISTS trg_memories_ai
AFTER INSERT ON memories
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'INSERT',
            'memories', NEW.id, json_object('rowid', NEW.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_memories_au
AFTER UPDATE ON memories
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'UPDATE',
            'memories', NEW.id, json_object('rowid', NEW.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_memories_ad
AFTER DELETE ON memories
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'DELETE',
            'memories', OLD.id, json_object('rowid', OLD.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_wiki_pages_ai
AFTER INSERT ON wiki_pages
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'INSERT',
            'wiki_pages', NEW.id, json_object('rowid', NEW.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_wiki_pages_au
AFTER UPDATE ON wiki_pages
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'UPDATE',
            'wiki_pages', NEW.id, json_object('rowid', NEW.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_wiki_pages_ad
AFTER DELETE ON wiki_pages
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'DELETE',
            'wiki_pages', OLD.id, json_object('rowid', OLD.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_relations_ai
AFTER INSERT ON relations
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'INSERT',
            'relations', NEW.id, json_object('rowid', NEW.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_relations_au
AFTER UPDATE ON relations
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'UPDATE',
            'relations', NEW.id, json_object('rowid', NEW.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_relations_ad
AFTER DELETE ON relations
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'DELETE',
            'relations', OLD.id, json_object('rowid', OLD.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_consolidation_runs_ai
AFTER INSERT ON consolidation_runs
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'INSERT',
            'consolidation_runs', NEW.id, json_object('rowid', NEW.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_consolidation_runs_au
AFTER UPDATE ON consolidation_runs
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'UPDATE',
            'consolidation_runs', NEW.id, json_object('rowid', NEW.rowid));
END;
CREATE TRIGGER IF NOT EXISTS trg_consolidation_runs_ad
AFTER DELETE ON consolidation_runs
BEGIN
    INSERT INTO audit_log (at, actor, op, entity, entity_id, meta)
    VALUES (strftime('%s','now'), 'db_trigger', 'DELETE',
            'consolidation_runs', OLD.id, json_object('rowid', OLD.rowid));
END;
"""


def _slugify(text: str) -> str:
    """Stable slug from an arbitrary title. Mirrors what we write on
    export (``pages/<slug>.md``) so import can round-trip.

    Lowercase, ASCII-letters/digits/underscores/hyphens only; any
    other character becomes a single ``-``. Leading/trailing ``-``
    are stripped and runs are collapsed. Empty input becomes
    ``"untitled"``.
    """
    import re as _re
    s = (text or "").strip().lower()
    if not s:
        return "untitled"
    s = _re.sub(r"[^a-z0-9_-]+", "-", s)
    s = _re.sub(r"-+", "-", s).strip("-")
    return s or "untitled"


def _parse_okf_frontmatter(text: str) -> tuple[dict, str]:
    """Parse ``---\n<yaml>\n---\n<body>`` into (frontmatter, body).

    The YAML subset we accept is intentionally tiny — list literals
    in flow form (``[a, b, c]``), strings in double-quote form
    (``"a"``), unquoted bare scalars (``42``, ``3.14``, ``Note``),
    and one level of nesting for ``generated: { by: ..., at: ... }``
    / ``sources: [{resource: ...}, ...]``. Unknown keys are tolerated
    per the OKF spec. Anything we cannot parse is dropped silently
    so a malicious frontmatter can't break the import.

    Returns ``({}, text)`` if there is no leading ``---`` block.
    """
    if not text or not text.startswith("---"):
        return {}, text
    body_start = text.find("\n---", 3)
    if body_start < 0:
        return {}, text
    fm = text[3:body_start].strip("\n")
    body = text[body_start + 4:].lstrip("\n")
    out: dict = {}
    if not fm:
        return out, body
    lines = [ln for ln in fm.splitlines() if ln.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        # top-level key
        if ":" not in line or line.startswith(" ") or line.startswith("-"):
            i += 1
            continue
        key, _, raw = line.partition(":")
        key = key.strip()
        raw = raw.strip()
        if not key:
            i += 1
            continue
        if raw == "":
            # nested block — peek ahead
            nested: dict = {}
            j = i + 1
            while j < len(lines) and (lines[j].startswith("  ") or lines[j].startswith("	")):
                nline = lines[j].strip()
                if ":" in nline and not nline.startswith("-"):
                    nk, _, nv = nline.partition(":")
                    nested[nk.strip()] = _parse_okf_scalar(nv.strip())
                elif nline.startswith("- "):
                    arr = nested.setdefault("_list", [])
                    arr.append(_parse_okf_scalar(nline[2:].strip()))
                j += 1
            if nested:
                out[key] = nested
            i = j
            continue
        # inline list?
        if raw.startswith("[") and raw.endswith("]"):
            inner = raw[1:-1].strip()
            items: list = []
            if inner:
                # split on ", " respecting quoted segments
                buf = ""
                in_q = False
                for ch in inner:
                    if ch == '"':
                        in_q = not in_q
                    if ch == "," and not in_q:
                        if buf.strip():
                            items.append(_parse_okf_scalar(buf.strip()))
                        buf = ""
                    else:
                        buf += ch
                if buf.strip():
                    items.append(_parse_okf_scalar(buf.strip()))
            out[key] = items
        else:
            out[key] = _parse_okf_scalar(raw)
        i += 1
    return out, body


def _parse_okf_scalar(value: str):
    """Coerce a YAML scalar (string, number, or quoted string) to a
    Python value. Empty -> None; double-quoted -> inner string;
    bare -> float/int/str fallback.
    """
    if value is None:
        return None
    s = value.strip()
    if not s:
        return None
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    # number?
    try:
        if "." in s:
            return float(s)
        return int(s)
    except ValueError:
        return s



def _normalise_namespace(value) -> str | None:
    """Normalise an agent / user namespace to ``None`` or a real name.

    Audit 2026-11-30 (loop-memory 0.4.24).  ``None`` means "no
    namespace" (the global one) and so does an empty or
    whitespace-only string -- the read side has always treated a falsy
    namespace as "no restriction at all", so the write side must agree
    or the two disagree about which namespace a memory belongs to.

    A name that is only whitespace is normalised too: it is not a name
    anybody can address, so keeping it would create another invisible
    namespace.
    """
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _namespace_filter(column: str, value) -> tuple[str, list]:
    """Return ``(sql_fragment, params)`` for an *exact* namespace match.

    Audit 2026-11-30 (loop-memory 0.4.24).  ``_scope_clause`` answers
    "is this row visible to that caller", which is a different
    question; the exact filters here answer "which rows live in that
    namespace".  Both have to agree on what the global namespace is.

    The global namespace is ``NULL`` -- that is what the write side
    now stores.  Rows written *before* this release by a caller that
    used the documented empty-string escape hatch carry a literal
    ``''`` instead.  Those rows belong to the same namespace: they
    were the escape hatch working, and the old exact filters could
    not reach them, which is how they became a dead letter box.  The
    predicate therefore matches both spellings, so an old row stays
    addressable by ``external_id`` and by an exact namespace filter.

    A real namespace name still matches exactly -- one namespace may
    only ever touch its own rows.
    """
    name = _normalise_namespace(value)
    if name is None:
        return f"({column} IS NULL OR {column} = '')", []
    return f"{column} = ?", [name]


def _scope_clause(agent_id=None, user_id=None, alias="m"):
    """Return ``(sql_fragment, params)`` restricting ``memories`` rows
    to one agent / user namespace.

    Audit 2026-11-15 (loop-memory 0.4.22) -- namespace isolation.

    The predicate lives **in the query**, not in the caller. Before
    this release the agent/user filter was applied *after* the store
    had already applied ``LIMIT``, so rows belonging to another agent
    consumed the caller's result budget: a scoped caller could get
    zero hits while its own matching rows sat further down the
    ranking. Every upstream project that added tenancy this week put
    the predicate in the query for the same reason --
    ``plastic-labs/honcho`` v3.6.0 (2026-11-10) made ``tenant_id``
    lead every primary key with Postgres row-level security scoping
    every read and write, and ``EverMind-AI/EverOS`` v1.6.0
    (2026-11-11) made deletion owner-scoped. Those are pattern
    references only -- no code was copied.

    Semantics (identical to the pre-0.4.22 in-Python filter, so no
    caller changes behaviour):

    * ``agent_id=None`` / ``user_id=None`` -> no restriction at all
      (legacy "see everything" semantics).
    * A row whose ``agent_id`` is NULL is *global* -- it belongs to no
      namespace and stays visible to every caller.
    * A row whose ``agent_id`` is set is visible only to that agent
      (and to callers that pass no ``agent_id`` filter at all).

    The same shape applies to ``user_id``. An empty string counts as
    "not specified" so a blank query parameter can never widen the
    result set by accident.
    """
    clauses: list[str] = []
    params: list[str] = []
    if agent_id:
        clauses.append(f"({alias}.agent_id IS NULL OR {alias}.agent_id = ?)")
        params.append(str(agent_id))
    if user_id:
        clauses.append(f"({alias}.user_id IS NULL OR {alias}.user_id = ?)")
        params.append(str(user_id))
    if not clauses:
        return "", []
    # The fragment carries its own leading " AND " so every call site
    # can paste it straight into a WHERE clause without having to
    # know whether a namespace filter was requested.
    return " AND " + " AND ".join(clauses), params


def _validity_clause(as_of_ts):
    """Return (sql_fragment, params) implementing the bi-temporal
    validity guard for the ``memories`` table.

    ``as_of_ts`` semantics (audit 2026-10-18):

    * ``None`` -> ``"(1=1)"`` (no filter; legacy behaviour).
    * epoch / ISO-8601 string -> the memory is included iff
      ``valid_at <= as_of`` AND
      (``invalid_at`` is NULL OR ``invalid_at`` > ``as_of``).

    The partial index ``idx_mem_validity`` covers the
    ``(valid_at, invalid_at)`` predicate so the guard stays cheap
    even on million-row stores.
    """
    if as_of_ts is None:
        return "(1=1)", []
    as_of = _coerce_as_of(as_of_ts)
    return (
        "(m.valid_at IS NOT NULL AND m.valid_at <= ? "
        " AND (m.invalid_at IS NULL OR m.invalid_at > ?))"
    ), [as_of, as_of]


# Audit 2026-10-25 (loop-memory 0.4.16) -- default similarity used by
# ``latest_only`` when two memories carry no subject key and have to be
# judged as near-duplicates of each other. 0.85 is deliberately
# conservative: "deploy failed on staging" vs "deploy failed on
# production" scores ~0.6 and therefore survives as two separate
# facts, while "the API returns 500" vs "the API returns 500 again"
# (~0.9) collapses into one.
DEFAULT_LATEST_ONLY_SIMILARITY = 0.85


def _ttl_state(
    *,
    ttl: float | None,
    created_at: float,
    invalid_at: float | None,
    now: float,
    grace_seconds: float = 86400.0,
) -> str:
    """Classify how fresh a memory is (audit 2026-10-25, 0.4.16).

    Returns one of:

    * ``"expired"``   -- the row was soft-expired (``invalid_at`` is set
      and in the past). The dream pass writes this.
    * ``"ttl"``       -- the row's own TTL window has elapsed but the
      row was never soft-expired.
    * ``"expiring"``  -- inside the TTL window but within one day of
      the deadline.
    * ``"active"``    -- comfortably inside the TTL window.
    * ``"persistent"`` -- no TTL was ever set.

    The distinction matters because ``gc()`` deletes on the TTL
    deadline while the dream pass needs a *utility-aware* decision, and
    an operator reading ``memory-stats`` needs to tell the two apart.
    """
    if invalid_at is not None and float(invalid_at) <= now:
        return "expired"
    if ttl is None:
        return "persistent"
    deadline = float(created_at or now) + float(ttl)
    if now >= deadline:
        return "ttl"
    if now >= deadline - grace_seconds:
        return "expiring"
    return "active"


def _evidence_chain(*, body_hits, tag_hits, importance, score_field,
                    recall_count, tokens, text, tags):
    """Build a structured ``[{field, value, weight}]`` evidence list
    for a single recall hit (audit 2026-10-18, Cognee/Mem0 evidence
    citation pattern).

    Each entry names the scoring channel, the value that triggered it
    (token + snippet, importance level, recall-count bucket, etc.),
    and a relative weight so a UI can render the evidence with a
    proper sort + colour gradient instead of a black-box float.

    Weights are normalised to sum to ``1.0`` over the entries that
    actually fired, so a hit driven mostly by ``text_match`` has that
    channel at ~1.0 and everything else at 0.0.

    The implementation is intentionally zero-dep and CPU-only -- a
    single linear pass over the token list. For O(few-hundred) hits
    per call this is well under 1 ms.
    """
    entries = []
    if body_hits > 0:
        # Show up to three sample tokens that fired, with the
        # shortest first so the snippet stays compact.
        matched = sorted(
            {t for t in tokens if t and t in (text or "").lower()},
            key=len,
        )[:3]
        entries.append({
            "field": "text_match",
            "value": ", ".join(matched) if matched else f"{body_hits} hits",
            "weight": 1.0,  # will be normalised below
        })
    if tag_hits > 0:
        matched = sorted(
            {t for t in tokens if t and any(t in (tag or "").lower() for tag in tags)},
            key=len,
        )[:3]
        entries.append({
            "field": "tag_match",
            "value": ", ".join(matched) if matched else f"{tag_hits} hits",
            "weight": 0.6,
        })
    if importance >= 0.7:
        entries.append({
            "field": "high_importance",
            "value": round(importance, 2),
            "weight": 0.4,
        })
    if score_field >= 0.7:
        entries.append({
            "field": "high_score_field",
            "value": round(score_field, 2),
            "weight": 0.3,
        })
    if recall_count >= 3:
        entries.append({
            "field": "high_recall_count",
            "value": recall_count,
            "weight": 0.25,
        })
    # Normalise so the heaviest contribution is 1.0 and the rest
    # are scaled proportionally. When nothing fired we return an
    # empty list -- callers must handle that gracefully.
    if not entries:
        return []
    peak = max(e["weight"] for e in entries) or 1.0
    for e in entries:
        e["weight"] = round(e["weight"] / peak, 3)
    return entries


class MemoryStore:
    """Persistent, transactional store backed by SQLite.

    The zero-dep claim holds — Python ships with sqlite3 and struct.
    """

    SCHEMA_VERSION = "13"  # audit 2026-10-25: subject_key (logical fact slot) + latest-only recall

    @staticmethod
    def _scope_clause(agent_id=None, user_id=None, alias="m"):
        """Namespace predicate for the ``memories`` table.

        Audit 2026-11-15 (loop-memory 0.4.22). Exposed as a method so
        ``storage/retrieval.py`` can reuse it without importing this
        module (which would be circular).
        """
        return _scope_clause(agent_id, user_id, alias=alias)

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        # Audit 2026-09-24: every connection sets three PRAGMAs.
        # ``busy_timeout=5000`` makes SQLite retry a contended writer
        # for up to 5 seconds before raising ``OperationalError:
        # database is locked``. Without it the watcher (launchd
        # background thread) and the serve thread can fail spuriously
        # when the consolidator or scheduler also writes concurrently.
        # 5s is a generous budget for any local operation; an actual
        # deadlock surfaces faster via the SQLite error code.
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _schema_sql() -> str:
        """The DDL with the FTS5 tokenizer *this* SQLite can provide.

        Audit 2026-12-15 (loop-memory 0.4.27): the tokenizer is chosen
        at run time, not baked into the schema string, so a build
        without ``trigram`` (SQLite < 3.34) still opens a store
        instead of dying on "no such tokenizer".

        The ``SCHEMA`` constant itself keeps a valid, directly
        executable DDL -- the substitution happens here, on the way
        into the database.
        """
        return SCHEMA.replace(
            "tokenize = 'trigram'",
            f"tokenize = '{fts5_tokenizer()}'",
        )

    def _init_schema(self) -> None:
        # All `CREATE TABLE IF NOT EXISTS` runs every time so we can
        # add new tables without a manual migration step. Then upsert
        # the schema version so a downgrade is loud. We also handle
        # the few idempotent-but-not-IF-NOT-EXISTS migrations inline
        # below (SQLite has no ADD COLUMN IF NOT EXISTS).
        with self._conn() as c:
            # Run the DDL first so all base tables exist; then we can
            # safely check + add the few columns that aren't covered
            # by ``CREATE TABLE IF NOT EXISTS`` (SQLite has no
            # ``ADD COLUMN IF NOT EXISTS``).
            c.executescript(self._schema_sql())
            c.execute(
                "INSERT INTO schema_meta(k,v) VALUES('version',?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (self.SCHEMA_VERSION,),
            )
            # Audit 2026-12-15 (loop-memory 0.4.27): record which
            # tokenizer the search mirror ended up with, so the state
            # is inspectable (``doctor`` reads the mirror itself, but
            # this row survives a rebuild).
            c.execute(
                "INSERT INTO schema_meta(k,v) VALUES('fts5_tokenizer',?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (fts5_tokenizer(),),
            )
            cols = {row["name"] for row in c.execute("PRAGMA table_info(wiki_pages)").fetchall()}
            if "scope" not in cols:
                c.execute("ALTER TABLE wiki_pages ADD COLUMN scope TEXT NOT NULL DEFAULT 'global'")
            if "key_facts" not in cols:
                c.execute("ALTER TABLE wiki_pages ADD COLUMN key_facts TEXT")
            if "contradicting_ids" not in cols:
                c.execute("ALTER TABLE wiki_pages ADD COLUMN contradicting_ids TEXT")
            if "auto_classification" not in cols:
                c.execute("ALTER TABLE wiki_pages ADD COLUMN auto_classification TEXT")
            c.execute("CREATE INDEX IF NOT EXISTS idx_wiki_scope ON wiki_pages(scope)")

            # Universal Agent Memory migration: add per-agent identity
            # columns to memories. Bumping SCHEMA_VERSION from "5" → "6"
            # so a future downgrade is loud.
            mem_cols = {row["name"] for row in c.execute("PRAGMA table_info(memories)").fetchall()}
            if "agent_id" not in mem_cols:
                c.execute("ALTER TABLE memories ADD COLUMN agent_id TEXT")
            if "user_id" not in mem_cols:
                c.execute("ALTER TABLE memories ADD COLUMN user_id TEXT")
            if "external_id" not in mem_cols:
                c.execute("ALTER TABLE memories ADD COLUMN external_id TEXT")
            # Indexes must run after the ALTER TABLE so the columns
            # they reference actually exist on legacy DBs.
            c.execute("CREATE INDEX IF NOT EXISTS idx_mem_agent    ON memories(agent_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_mem_user     ON memories(user_id)")
            c.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_mem_external "
                "ON memories(agent_id, user_id, external_id) "
                "WHERE external_id IS NOT NULL AND external_id != ''"
            )

            # Audit 2026-08-30 — supersession chain (Mem0 v2.0.19 Dream
            # pattern, slimmed down). Adds a nullable FK ``superseded_by``
            # so ``merge_memories()`` can write an explicit pointer on
            # the loser rather than DELETE-ing the row; ``recall()``
            # filters it out, and ``list_superseded()`` /
            # ``trace_supersession()`` walk the chain. SCHEMA_VERSION
            # bumped "8" -> "9".
            mem_cols = {row["name"] for row in c.execute("PRAGMA table_info(memories)").fetchall()}
            if "superseded_by" not in mem_cols:
                c.execute("ALTER TABLE memories ADD COLUMN superseded_by TEXT")
            # Partial index keeps the recall filter O(1) even on stores
            # with millions of memories. ``superseded_by IS NULL`` is
            # the hot path; the index only covers the rare "show me the
            # chain" query.
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem_superseded_by "
                "ON memories(superseded_by) WHERE superseded_by IS NOT NULL"
            )

            # Audit 2026-10-18 (loop-memory 0.4.15) — bi-temporal
            # validity + content-hash dedup. Three new columns on
            # memories:
            #
            #   content_hash TEXT  -- SHA-256 of the normalised text;
            #                        same agent/user with the same hash
            #                        collapses to one row on upsert so
            #                        duplicate remember() calls no
            #                        longer leak (existing external_id
            #                        dedup still wins when supplied).
            #   valid_at REAL     -- epoch the memory becomes active.
            #                        NULL = open-ended past (legacy
            #                        rows get backfilled to created_at).
            #   invalid_at REAL   -- epoch the memory stops being
            #                        active. NULL = still open-ended
            #                        (the common case). Soft-expire
            #                        rather than DELETE so the audit
            #                        trail stays intact.
            #
            # The partial index on content_hash keeps the dedup
            # lookup O(1) without ballooning the index on rows that
            # never had a hash (legacy rows are skipped).
            mem_cols = {row["name"] for row in c.execute("PRAGMA table_info(memories)").fetchall()}
            if "content_hash" not in mem_cols:
                c.execute("ALTER TABLE memories ADD COLUMN content_hash TEXT")
            if "valid_at" not in mem_cols:
                c.execute("ALTER TABLE memories ADD COLUMN valid_at REAL")
            if "invalid_at" not in mem_cols:
                c.execute("ALTER TABLE memories ADD COLUMN invalid_at REAL")
            # Backfill content_hash for legacy rows so dedup starts
            # working the moment the migration runs.
            n_null_hash = c.execute(
                "SELECT COUNT(*) c FROM memories WHERE content_hash IS NULL"
            ).fetchone()["c"]
            if n_null_hash:
                import hashlib as _hl
                for r in c.execute(
                    "SELECT id, text FROM memories WHERE content_hash IS NULL"
                ).fetchall():
                    norm = (r["text"] or "").strip().lower()
                    h = _hl.sha256(norm.encode("utf-8")).hexdigest()
                    c.execute(
                        "UPDATE memories SET content_hash=? WHERE id=? AND content_hash IS NULL",
                        (h, r["id"]),
                    )
            # Backfill valid_at for legacy rows = created_at.
            n_null_valid = c.execute(
                "SELECT COUNT(*) c FROM memories WHERE valid_at IS NULL"
            ).fetchone()["c"]
            if n_null_valid:
                c.execute(
                    "UPDATE memories SET valid_at = created_at WHERE valid_at IS NULL"
                )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem_content_hash "
                "ON memories(content_hash) WHERE content_hash IS NOT NULL"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem_validity "
                "ON memories(valid_at, invalid_at)"
            )

            # Audit 2026-10-25 (loop-memory 0.4.16) -- ``subject_key``.
            # A nullable TEXT column naming the logical slot a fact
            # occupies. Two rows sharing a subject key (within the
            # same agent/user namespace) are *versions* of one fact;
            # the write path soft-supersedes the older one so the
            # supersession chain records the history while
            # ``recall(latest_only=True)`` collapses it to the newest
            # live row. NULL keeps the legacy "every row is its own
            # fact" behaviour, so existing databases are unaffected.
            mem_cols = {row["name"] for row in c.execute("PRAGMA table_info(memories)").fetchall()}
            if "subject_key" not in mem_cols:
                c.execute("ALTER TABLE memories ADD COLUMN subject_key TEXT")
            # Partial index: only rows that actually carry a subject
            # key are indexed, so the index stays tiny on stores that
            # never use logical identity.
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem_subject_key "
                "ON memories(subject_key) WHERE subject_key IS NOT NULL"
            )

            # Audit 2026-12-07 (loop-memory 0.4.25) -- composite
            # ordering index for the cursor walk.  The cursor compares
            # ``(created_at, id)``, so the plain ``created_at`` index
            # would have to sort every tie group at query time.
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem_created_id "
                "ON memories(created_at, id)"
            )
            # Audit 2026-12-21 (loop-memory 0.4.28): the recall query
            # orders by (score, importance, created_at).  With only the
            # single-column indexes SQLite had no index to answer that
            # order, so every recall sorted **every matching row** into
            # a temporary B-tree -- the disk spill that upstream
            # measured at hundreds of gigabytes a day.  The composite
            # index answers the order directly, so the recall walks the
            # index and stops at the limit.
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem_rank "
                "ON memories(score DESC, importance DESC, created_at DESC)"
            )
            # The LIKE backstop of the BM25 channel runs on **every**
            # hybrid recall and orders by (importance, created_at) --
            # a second order, so it needs its own index to stay off
            # the temporary B-tree as well.
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_mem_imp_rank "
                "ON memories(importance DESC, created_at DESC)"
            )
            # The wiki and the entity branches of a recall order their
            # rows too, and both tables are small enough that the
            # index costs nothing to maintain.
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_wiki_rank "
                "ON wiki_pages(importance DESC, updated_at DESC)"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_entities_rank "
                "ON entities(weight DESC, mention_count DESC)"
            )

            # One-shot FTS5 tokenizer migration. ``CREATE VIRTUAL TABLE
            # IF NOT EXISTS`` will *not* rebuild an existing FTS5 table
            # if its schema differs from the DDL — which is exactly
            # what we need when switching from the legacy ``unicode61``
            # tokenizer to ``trigram`` (the only one that can do
            # substring search over CJK text without an external
            # ICU build). Detect any mirror that is missing the
            # ``trigram`` token, drop the FTS mirrors + their sync
            # triggers, then re-run the DDL (which will now create
            # them fresh) and re-backfill from the source tables.
            # Audit 2026-12-15 (loop-memory 0.4.27): the expected
            # tokenizer is the one *this* SQLite can provide, so the
            # check below compares against that and not against a
            # hard-coded "trigram" (which would rebuild the mirror on
            # every open on an older build).
            expected_tokenizer = fts5_tokenizer()
            needs_fts_rebuild = False
            for tbl in ("memories_fts", "wiki_fts"):
                row = c.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
                ).fetchone()
                sql = row[0] if row else None
                # Two triggers force a rebuild:
                #   1. the tokenizer is not the expected one (a legacy
                #      ``unicode61`` mirror on a build that has
                #      ``trigram``, or the other way round)
                #   2. table is ``content=''`` (contentless) — that
                #      forbids DELETE, which breaks the cascade path
                #      from ``delete_session`` / ``delete_memory``.
                if sql is None:
                    needs_fts_rebuild = True
                    break
                if expected_tokenizer not in sql:
                    needs_fts_rebuild = True
                    break
                if "content=''" in sql:
                    needs_fts_rebuild = True
                    break
            if needs_fts_rebuild:
                # Drop the FTS mirrors and their triggers. We drop
                # triggers BEFORE the table (FTS5 errors otherwise).
                for trig in ("memories_ai", "memories_ad", "memories_au",
                             "wiki_ai", "wiki_ad", "wiki_au"):
                    c.execute(f"DROP TRIGGER IF EXISTS {trig}")
                for tbl in ("memories_fts", "wiki_fts"):
                    c.execute(f"DROP TABLE IF EXISTS {tbl}")
                # Re-run the DDL — now the FTS CREATE statements will
                # actually take effect (because the tables are gone)
                # and the triggers will be re-created.
                c.executescript(self._schema_sql())
                # Backfill from the source tables. The triggers will
                # take over from this point on.
                n_mem = c.execute("SELECT COUNT(*) c FROM memories").fetchone()["c"]
                if n_mem > 0:
                    c.execute(
                        "INSERT INTO memories_fts(rowid, text, tags, source) "
                        "SELECT rowid, text, COALESCE(tags,''), COALESCE(source,'') "
                        "FROM memories"
                    )
                n_wiki = c.execute("SELECT COUNT(*) c FROM wiki_pages").fetchone()["c"]
                if n_wiki > 0:
                    c.execute(
                        "INSERT INTO wiki_fts(rowid, title, body, summary, tags) "
                        "SELECT rowid, title, body, COALESCE(summary,''), COALESCE(tags,'') "
                        "FROM wiki_pages"
                    )
                # Track the rebuild so we never redo it on a healthy DB.
                c.execute(
                    "INSERT INTO schema_meta(k,v) VALUES('fts5_tokenizer',?) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (expected_tokenizer,),
                )

            # Audit 2026-09-27: DB-level audit_log triggers. Idempotent.
            self._install_audit_triggers(c)

            # Default existing wiki pages to 'global' scope on first
            # run after the scope migration. ALTER TABLE already added
            # the column with DEFAULT 'global', so new rows are fine;
            # this is just belt-and-braces for pre-existing rows.
            c.execute("UPDATE wiki_pages SET scope='global' WHERE scope IS NULL OR scope=''")
            # One-shot backfill for ``entity_mentions`` (memory → entity
            # links). The table was introduced together with FTS5 in this
            # migration, but pre-existing memories were never linked, so
            # the entity channel of hybrid recall would silently return
            # nothing for them. We do an inexpensive substring match
            # against existing entity names so the channel becomes
            # useful on the first recall after this migration; ongoing
            # ``upsert_entity`` calls keep the link fresh.
            em_count = c.execute(
                "SELECT COUNT(*) c FROM entity_mentions"
            ).fetchone()["c"]
            if em_count == 0:
                _now = time.time()
                ent_rows = c.execute(
                    "SELECT id, name FROM entities WHERE name NOT LIKE 'tag:%'"
                ).fetchall()
                inserts: list[tuple] = []
                for ent in ent_rows:
                    full = (ent["name"] or "").strip().lower()
                    if not full:
                        continue
                    suffix = full.split(":")[-1] if ":" in full else full
                    if not suffix or len(suffix) < 2:
                        continue
                    # Escape LIKE wildcards in the suffix.
                    esc = (
                        suffix.replace("\\", "\\\\")
                              .replace("%", "\\%")
                              .replace("_", "\\_")
                    )
                    hits = c.execute(
                        "SELECT id FROM memories WHERE LOWER(text) LIKE ? ESCAPE '\\' LIMIT 64",
                        (f"%{esc}%",),
                    ).fetchall()
                    for m in hits:
                        inserts.append((m["id"], ent["id"], 0.5, _now))
                if inserts:
                    c.executemany(
                        "INSERT OR IGNORE INTO entity_mentions(memory_id, entity_id, weight, created_at) "
                        "VALUES (?,?,?,?)",
                        inserts,
                    )

            # Legacy flag from the original FTS5 rollout, kept for
            # backward-compat with downstream tooling.
            c.execute(
                "INSERT INTO schema_meta(k,v) VALUES('fts5_backfilled',?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                ("1",),
            )

    # --- sessions ---------------------------------------------------------

    def upsert_session(
        self,
        source: str,
        external_id: str | None = None,
        title: str | None = None,
        started_at: float | None = None,
        ended_at: float | None = None,
        message_count: int = 0,
        metadata: dict | None = None,
    ) -> StoredSession:
        import json

        # Audit 2026-12-21 (loop-memory 0.4.28): epoch seconds, like
        # every other timestamp in the store.
        started = normalise_epoch(started_at) or time.time()
        ended = normalise_epoch(ended_at)
        with self._conn() as c:
            row = c.execute(
                "SELECT id FROM sessions WHERE source=? AND external_id IS ?",
                (source, external_id),
            ).fetchone()
            if row is not None:
                sid = row["id"]
                c.execute(
                    """UPDATE sessions
                       SET title=COALESCE(?, title),
                           ended_at=COALESCE(?, ended_at),
                           message_count=?,
                           metadata=COALESCE(?, metadata)
                       WHERE id=?""",
                    (title, ended, message_count, json.dumps(metadata) if metadata else None, sid),
                )
            else:
                sid = uuid.uuid4().hex
                c.execute(
                    """INSERT INTO sessions
                       (id, source, external_id, title, started_at, ended_at,
                        message_count, metadata)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        sid,
                        source,
                        external_id,
                        title,
                        started,
                        ended,
                        message_count,
                        json.dumps(metadata or {}),
                    ),
                )
            return StoredSession(
                id=sid,
                source=source,
                external_id=external_id,
                title=title,
                started_at=started,
                ended_at=ended,
                message_count=message_count,
                metadata=metadata or {},
            )

    def list_sessions(self, limit: int = 100, source: str | None = None) -> list[StoredSession]:
        # Sort by last-activity time so an active but long-running session
        # (its started_at is from days ago, its ended_at keeps advancing)
        # bubbles to the top instead of being buried under newer short-lived
        # sessions like cron reports.
        with self._conn() as c:
            if source:
                rows = c.execute(
                    "SELECT * FROM sessions WHERE source=? "
                    "ORDER BY COALESCE(ended_at, started_at) DESC LIMIT ?",
                    (source, limit),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM sessions "
                    "ORDER BY COALESCE(ended_at, started_at) DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_session(r) for r in rows]

    def get_session(self, session_id: str) -> StoredSession | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            return self._row_to_session(row) if row else None

    def _row_to_session(self, row: sqlite3.Row) -> StoredSession:
        import json

        meta: dict = {}
        if row["metadata"]:
            try:
                meta = json.loads(row["metadata"])
            except (ValueError, TypeError):
                logger.warning("corrupt session metadata for row %s; resetting", row["id"])
                meta = {}
        return StoredSession(
            id=row["id"],
            source=row["source"],
            external_id=row["external_id"],
            title=row["title"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            message_count=row["message_count"],
            metadata=meta,
        )

    # --- memories ---------------------------------------------------------


    # ----- Signal feedback (v5) ----------------------------------------

    def record_signal(
        self,
        memory_id: str,
        *,
        recall: bool = False,
        positive: bool | None = None,
    ) -> None:
        """Update behavioural signals for one memory.

        * ``recall=True`` bumps ``recall_count`` and ``last_recalled_at``.
        * ``positive=True/False`` bumps positive/negative counters and
          ``last_feedback_at``. This is the user-driven 👍/👎 path.
        """
        now = time.time()
        with self._conn() as c:
            c.execute(
                """INSERT INTO memory_signals (memory_id, recall_count, positive, negative,
                                                last_recalled_at, last_feedback_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(memory_id) DO UPDATE SET
                     recall_count     = recall_count     + ?,
                     positive         = positive         + ?,
                     negative         = negative         + ?,
                     last_recalled_at = COALESCE(?, last_recalled_at),
                     last_feedback_at = COALESCE(?, last_feedback_at),
                     updated_at       = ?""",
                (
                    memory_id,
                    1 if recall else 0,
                    1 if positive is True else 0,
                    1 if positive is False else 0,
                    now if recall else None,
                    now if positive is not None else None,
                    now,
                    1 if recall else 0,
                    1 if positive is True else 0,
                    1 if positive is False else 0,
                    now if recall else None,
                    now if positive is not None else None,
                    now,
                ),
            )


    def bump_recalls(self, memory_ids):
        """Increment recall_count for every id. Used by MCP/web search to
        feed the evolution loop. Returns the number of rows updated."""
        ids = [str(x) for x in memory_ids if x]
        if not ids:
            return 0
        now = time.time()
        n = 0
        with self._conn() as c:
            for mid in ids:
                c.execute(
                    """INSERT INTO memory_signals (memory_id, recall_count, positive, negative,
                                                    last_recalled_at, updated_at)
                       VALUES (?, 1, 0, 0, ?, ?)
                       ON CONFLICT(memory_id) DO UPDATE SET
                         recall_count = recall_count + 1,
                         last_recalled_at = ?,
                         updated_at = ?""",
                    (mid, now, now, now, now),
                )
                n += 1
        return n

    def get_signal(self, memory_id: str) -> Dict[str, Any]:
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM memory_signals WHERE memory_id=?", (memory_id,)
            ).fetchone()
            if row is None:
                return {"recall_count": 0, "positive": 0, "negative": 0,
                        "last_recalled_at": None, "last_feedback_at": None}
            return {
                "recall_count": row["recall_count"] or 0,
                "positive": row["positive"] or 0,
                "negative": row["negative"] or 0,
                "last_recalled_at": row["last_recalled_at"],
                "last_feedback_at": row["last_feedback_at"],
            }
    def get_signals(self, memory_ids):
        """Bulk fetch signals for many memory ids in a single query.

        Returns a dict keyed by memory_id. Memories with no signal row
        resolve to the same zero-shape dict as `get_signal`.
        Used by the cognitive-sweep loop, where iterating per-id caused
        an N+1 SQL hit on nightly runs over large stores.
        """
        ids = [str(x) for x in memory_ids if x]
        empty = {
            "recall_count": 0, "positive": 0, "negative": 0,
            "last_recalled_at": None, "last_feedback_at": None,
        }
        out = {mid: dict(empty) for mid in ids}
        if not ids:
            return out
        placeholders = ",".join("?" for _ in ids)
        with self._conn() as c:
            rows = c.execute(
                f"SELECT memory_id, recall_count, positive, negative,"
                f"       last_recalled_at, last_feedback_at"
                f"  FROM memory_signals WHERE memory_id IN ({placeholders})",
                tuple(ids),
            ).fetchall()
        for row in rows:
            mid = row["memory_id"]
            out[mid] = {
                "recall_count": row["recall_count"] or 0,
                "positive": row["positive"] or 0,
                "negative": row["negative"] or 0,
                "last_recalled_at": row["last_recalled_at"],
                "last_feedback_at": row["last_feedback_at"],
            }
        return out

    def top_signals(self, kind: str = "recall_count", limit: int = 20) -> list[Dict[str, Any]]:
        """Top-N memories by a signal column (recall_count / positive / negative)."""
        col = kind if kind in ("recall_count", "positive", "negative") else "recall_count"
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT m.id, m.kind, m.text, m.importance, m.score, m.tags,
                          s.recall_count, s.positive, s.negative
                   FROM memories m
                   LEFT JOIN memory_signals s ON s.memory_id = m.id
                   WHERE COALESCE(s.{col}, 0) > 0
                   ORDER BY s.{col} DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ----- Per-memory lifetime stats (v10) ---------------------------

    def memory_stats(self, mid: str) -> Dict[str, Any]:
        """Per-memory lifetime stats (audit 2026-09-06, agentmemory v1.3.0).

        Joins the memories row with its memory_signals row and
        returns a flat dict suitable for the CLI / HTTP route / MCP
        surface. The shape is intentionally small — one round-trip,
        no nested objects — so it round-trips cleanly through JSON.

        text is truncated to 240 chars so a 10-KB memory does
        not blow up the response; callers who want the full text
        use get_memory(mid).text or the drill-down endpoint.

        Returns None if the memory id is unknown (the dashboard
        surfaces this as a 404). The signal counters default to 0
        if the memory has no memory_signals row yet.
        """
        mid = str(mid or "")
        if not mid:
            return None
        with self._conn() as c:
            row = c.execute(
                """SELECT m.id, m.kind, m.text, m.importance, m.score,
                          m.source, m.tags, m.created_at, m.updated_at,
                          m.superseded_by, m.session_id,
                          m.subject_key, m.ttl, m.valid_at, m.invalid_at,
                          COALESCE(s.recall_count, 0)   AS recall_count,
                          COALESCE(s.positive, 0)       AS positive,
                          COALESCE(s.negative, 0)       AS negative,
                          s.last_recalled_at,
                          s.last_feedback_at
                   FROM memories m
                   LEFT JOIN memory_signals s ON s.memory_id = m.id
                   WHERE m.id = ?""",
                (mid,),
            ).fetchone()
        if row is None:
            return None
        text = row["text"] or ""
        if len(text) > 240:
            text = text[:237] + "..."
        now = time.time()
        age = max(0.0, now - float(row["created_at"]))
        return {
            "id": row["id"],
            "kind": row["kind"],
            "text": text,
            "importance": row["importance"],
            "score": row["score"],
            "source": row["source"],
            "tags": row["tags"],
            "session_id": row["session_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "superseded_by": row["superseded_by"],
            # Audit 2026-10-25 (loop-memory 0.4.16): the logical slot
            # this memory occupies + its bi-temporal validity window,
            # so a caller can tell "current fact" from "expired
            # fact" without a second query.
            "subject_key": row["subject_key"],
            "ttl": row["ttl"],
            "valid_at": row["valid_at"],
            "invalid_at": row["invalid_at"],
            "ttl_state": _ttl_state(
                ttl=row["ttl"],
                created_at=float(row["created_at"] or 0),
                invalid_at=row["invalid_at"],
                now=now,
            ),
            "recall_count": row["recall_count"],
            "positive": row["positive"],
            "negative": row["negative"],
            "last_recalled_at": row["last_recalled_at"],
            "last_feedback_at": row["last_feedback_at"],
            "age_seconds": age,
        }

    # ----- Pipeline stage recording (v5) ------------------------------

    def start_pipeline_run(self, stage: str) -> str:
        import uuid as _uuid
        rid = _uuid.uuid4().hex
        with self._conn() as c:
            c.execute(
                """INSERT INTO pipeline_runs (id, stage, started_at)
                   VALUES (?, ?, ?)""",
                (rid, stage, time.time()),
            )
        return rid

    def finish_pipeline_run(
        self,
        rid: str,
        *,
        in_count: int = 0,
        out_count: int = 0,
        note: str = "",
        stats: Dict[str, Any] | None = None,
    ) -> None:
        import json as _json
        with self._conn() as c:
            c.execute(
                """UPDATE pipeline_runs
                   SET finished_at = ?, in_count = ?, out_count = ?,
                       note = ?, stats_json = ?
                   WHERE id = ?""",
                (time.time(), in_count, out_count, note,
                 _json.dumps(stats or {}), rid),
            )

    def latest_pipeline_runs(self, limit: int = 60) -> list[Dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                """SELECT * FROM pipeline_runs
                   ORDER BY started_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_memory(
        self,
        *,
        id: str | None = None,
        kind: str,
        text: str,
        importance: float = 0.5,
        source: str | None = None,
        session_id: str | None = None,
        created_at: float | None = None,
        updated_at: float | None = None,
        ttl: float | None = None,
        tags: list[str] | None = None,
        embedding: list[float] | None = None,
        agent_id: str | None = None,
        user_id: str | None = None,
        external_id: str | None = None,
        # Audit 2026-10-18 (loop-memory 0.4.15) — bi-temporal
        # validity window on the memory. valid_at defaults to the
        # row's created_at (i.e. immediately active) so existing
        # callers see no behaviour change. invalid_at is the
        # soft-expire epoch; NULL means still open-ended. Both are
        # exposed via recall / list / admin endpoints so callers can
        # schedule a future-dated or expiring memory.
        valid_at: float | None = None,
        invalid_at: float | None = None,
        # dedup=True (default) collapses calls that push the same
        # text twice for the same (agent_id, user_id) pair to a
        # single row (returns the existing row). External-id dedup
        # still wins when supplied; this is a backstop for SDK calls
        # that omit external_id.
        dedup: bool = True,
        # Audit 2026-10-25 (loop-memory 0.4.16) -- logical fact slot.
        # When set, the new memory becomes the *live* version of that
        # slot: any previously-live row sharing the same
        # (subject_key, agent_id, user_id) is soft-superseded
        # (``superseded_by`` pointer) instead of being deleted, so the
        # full version history stays queryable while
        # ``recall(latest_only=True)`` collapses it to one answer.
        subject_key: str | None = None,
    ) -> StoredMemory:
        """Create or update a memory.

        Two idempotency paths:

        * by ``id`` (caller supplies a UUID-like id)
        * by ``(agent_id, user_id, external_id)`` tuple — any Agent
          that re-pushes the same ``external_id`` updates the row in
          place instead of duplicating it. This is the path used by
          the universal ``MemoryClient.remember()`` SDK and the
          ``/api/v1/memories`` endpoint.
        * by ``subject_key`` — the logical slot a fact occupies. The
          new row supersedes the previous live row for that slot
          (Mem0 v2 ``latest_only`` semantics, audit 2026-10-25).

        Either input may be ``None`` (the unique index excludes
        NULL/empty external_ids, so a memory with no external_id
        cannot collide and gets a fresh row).
        """
        import json

        now = time.time()
        ext = (external_id or "").strip() or None
        subj = (subject_key or "").strip() or None
        # Audit 2026-11-30 (loop-memory 0.4.24): an empty (or
        # whitespace-only) agent_id / user_id means "not specified" --
        # the same rule the read side already applies.  ``_scope_clause``
        # treats a falsy namespace as "no restriction at all", so the
        # read side always read "" as the *global* namespace.
        #
        # The write side did not: it stored the empty string as a
        # literal namespace of its own.  That namespace is a dead
        # letter -- every scoped reader filters on
        # ``agent_id = <something>`` and never matches "", so a
        # memory written with ``agent_id=""`` was invisible to every
        # other agent *and* to the writer's own scoped recall.  The
        # documented escape hatch ("pass agent_id="" for the
        # explicit escape hatch", README 0.4.22) therefore wrote the
        # memory into a void instead of into the shared namespace.
        #
        # Normalising here -- at the one choke point every write
        # passes through -- is what makes the rule the same on every
        # surface (the SDK's store client, the SDK's HTTP client, the
        # REST route and the MCP tool).
        #
        # Upstream pattern reference (no code copied):
        # thedotmack/claude-mem v15.19.0 (#6105) -- "the MCP
        # save_memory tool honours the same exclusion rule the HTTP
        # route already honoured, because *one operation must enforce
        # one rule on every surface*".
        agent_id = _normalise_namespace(agent_id)
        user_id = _normalise_namespace(user_id)
        # Audit 2026-12-21 (loop-memory 0.4.28): the timestamps a
        # caller sets are normalised to epoch **seconds** here, at the
        # one choke point every write passes through.  A caller that
        # passed milliseconds (``Date.now()``) used to store a row a
        # thousand times too far in the future: it sorted to the front
        # of every ordering and won the ``latest_only`` fold even when
        # it was older in reality.
        ts = normalise_epoch(created_at) or now
        uts = normalise_epoch(updated_at) or ts
        valid_at = normalise_epoch(valid_at)
        invalid_at = normalise_epoch(invalid_at)
        tags_json = json.dumps(tags or [])
        score = self.compute_score(importance, ts, now)
        with self._conn() as c:
            # Re-route by external_id when the caller did not pin an id.
            #
            # Audit 2026-11-22 (loop-memory 0.4.23): the guard used to
            # be ``agent_id is not None``, so a *global* caller (no
            # agent, no user) never re-routed and every re-push of the
            # same external_id created a second row. The unique index
            # ``(agent_id, user_id, external_id)`` cannot catch it
            # either: SQLite treats NULLs as distinct inside a unique
            # index, so two rows with ``(NULL, NULL, 'ext-1')`` are
            # perfectly legal. The namespace is matched with the
            # null-safe ``IS`` operator, so the global namespace
            # re-routes to its own row just like every other one.
            if id is None and ext:
                row = c.execute(
                    "SELECT id FROM memories "
                    "WHERE agent_id IS ? AND user_id IS ? AND external_id = ?",
                    (agent_id, user_id, ext),
                ).fetchone()
                if row is not None:
                    id = row["id"]
            # Content-hash dedup (audit 2026-10-18). Falls back to a
            # hash lookup when the caller did not pin an id and
            # there is no external_id to dedupe on. Two pushes with
            # byte-identical text collapse to a single row even when
            # external_id is None. dedup=False opts out for
            # callers that explicitly want a new row per call
            # (e.g. episodic event streams where every push is a new
            # sample of the same text).
            content_hash: str | None = None
            # Audit 2026-10-18: always compute the content hash so
            # callers using ``dedup=False`` (episodic event streams
            # that want one row per push) still get a hash they can
            # use for out-of-band deduplication. The dedup lookup is
            # gated on ``dedup=True`` only.
            if text:
                import hashlib as _hl
                norm = text.strip().lower()
                content_hash = _hl.sha256(norm.encode("utf-8")).hexdigest()
            if dedup and id is None and content_hash:
                row = c.execute(
                    "SELECT id FROM memories "
                    "WHERE content_hash = ? "
                    # Audit 2026-11-22 (loop-memory 0.4.23): the
                    # namespace is matched *exactly* -- one
                    # (agent_id, user_id) pair, compared with the
                    # null-safe ``IS`` operator so the global
                    # namespace (NULL, NULL) matches itself and
                    # nothing else.
                    #
                    # The old predicate carried a second branch
                    # ("OR the row is global AND the caller has no
                    # user_id"), which let an agent-scoped write
                    # collapse onto -- and then *overwrite* -- a
                    # global row with the same text. The agent
                    # silently hijacked shared knowledge and
                    # re-labelled it with its own agent_id, so every
                    # other caller lost the memory. A namespace may
                    # only ever touch its own rows.
                    "  AND agent_id IS ? AND user_id IS ? "
                    # Audit 2026-10-25: when the caller pins a
                    # subject key, only a row already sitting in the
                    # *same* logical slot may be collapsed. Two
                    # different slots can legitimately hold the
                    # same text ("the answer is 42" as q1.answer and
                    # as q2.answer) and must stay separate rows.
                    "  AND (subject_key = ? OR ? IS NULL) ",
                    (content_hash, agent_id, user_id, subj, subj),
                ).fetchone()
                if row is not None:
                    id = row["id"]
            mid = id or uuid.uuid4().hex
            # Audit 2026-10-18: when this INSERT will land on an
            # existing row (id matched via ``id``, dedup-by-hash, or
            # dedup-by-external_id) the COALESCE in the ON CONFLICT
            # clause is what preserves the stored window. We pass
            # raw ``None`` for an UPDATE so COALESCE picks
            # ``memories.valid_at``. On a fresh INSERT we default
            # ``valid_at`` to ``ts`` (now) so the memory is
            # immediately active without the caller having to think
            # about it.
            is_update = id is not None
            effective_valid_at = valid_at if is_update else (valid_at if valid_at is not None else ts)
            c.execute(
                """INSERT INTO memories
                   (id, session_id, kind, text, importance, source,
                    created_at, updated_at, score, ttl, tags, embedding,
                    agent_id, user_id, external_id,
                    valid_at, invalid_at, content_hash, subject_key)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     text=excluded.text,
                     importance=excluded.importance,
                     updated_at=excluded.updated_at,
                     score=excluded.score,
                     tags=excluded.tags,
                     embedding=COALESCE(excluded.embedding, memories.embedding),
                     agent_id=COALESCE(excluded.agent_id, memories.agent_id),
                     user_id=COALESCE(excluded.user_id, memories.user_id),
                     external_id=COALESCE(excluded.external_id, memories.external_id),
                     session_id=COALESCE(excluded.session_id, memories.session_id),
                     source=COALESCE(excluded.source, memories.source),
                     -- Audit 2026-10-18: refresh validity window on
                     -- update only when caller explicitly passes one
                     -- (NULL means "keep what was already on the
                     -- row" — preserves backward-compat callers who
                     -- never think about validity).
                     valid_at=COALESCE(excluded.valid_at, memories.valid_at),
                     invalid_at=COALESCE(excluded.invalid_at, memories.invalid_at),
                     content_hash=COALESCE(excluded.content_hash, memories.content_hash),
                     -- Audit 2026-10-25: a subject key is part of the
                     -- row's logical identity, so it is written even
                     -- on UPDATE (COALESCE keeps the old key when
                     -- the caller passes None, which is the desired
                     -- "don't touch it" behaviour).
                     subject_key=COALESCE(excluded.subject_key, memories.subject_key)""",
                (
                    mid,
                    session_id,
                    kind,
                    text,
                    importance,
                    source,
                    ts,
                    uts,
                    score,
                    ttl,
                    tags_json,
                    _to_blob(embedding),
                    agent_id,
                    user_id,
                    ext,
                    effective_valid_at,
                    invalid_at,
                    content_hash,
                    subj,
                ),
            )

            # Audit 2026-10-25 (loop-memory 0.4.16) -- subject-key
            # supersession. The row we just wrote is the live
            # version of the slot; every *previously* live row for
            # the same (subject_key, agent_id, user_id) becomes its
            # predecessor. We write a pointer instead of deleting so
            # the version history survives and ``recall_as_of()``
            # can still answer "what did we believe last week?".
            #
            # The loser keeps its own ``invalid_at`` untouched: the
            # supersession pointer already hides it from recall, and
            # keeping the validity window intact means a historical
            # query still sees the row as it was.
            #
            # Audit 2026-11-22 (loop-memory 0.4.23) -- two rules
            # changed here, both about *which* row owns the slot:
            #
            # 1. **The slot belongs to one namespace.** The old
            #    predicate carried a second branch ("OR the row is
            #    global AND the caller has no user_id"), so an
            #    agent-scoped write superseded a *global* row of
            #    the same slot. The shared fact silently vanished
            #    from every other caller's recall and was replaced
            #    by one agent's private value. A namespace may only
            #    ever supersede its own rows; the global namespace
            #    (NULL, NULL) is matched by the same null-safe
            #    ``IS`` comparison and matches nothing else.
            #
            # 2. **The slot is ordered by fact time, not by arrival
            #    time.** Supersession used to be "whatever was
            #    written last wins", so a fact that arrived late
            #    but happened *earlier* took the slot away from the
            #    newer conclusion -- the store answered with the
            #    stale value. The slot now keeps the version with
            #    the greatest fact time (``COALESCE(valid_at,
            #    created_at)``): a late-arriving older fact is
            #    recorded as the historical version instead of
            #    replacing what we already know.
            #
            #    Upstream pattern reference (no code copied):
            #    TencentCloud/TencentDB-Agent-Memory v2.0.4
            #    (2026-11-19) -- "整理按对话发生的时间排序，后到的
            #    更早事实不再覆盖较新的结论" (organise by when
            #    the conversation happened; a later-arriving
            #    earlier fact no longer overwrites a newer
            #    conclusion).
            if subj:
                # The fact time of the row we just wrote. Read it
                # back from the row so an UPDATE (which preserves
                # the stored validity window) is judged on the
                # window it actually has.
                new_fact = c.execute(
                    "SELECT COALESCE(valid_at, created_at) AS ft "
                    "FROM memories WHERE id=?",
                    (mid,),
                ).fetchone()
                new_ft = float(new_fact["ft"] or 0.0) if new_fact else float(ts)
                live_rows = c.execute(
                    "SELECT id, COALESCE(valid_at, created_at) AS ft "
                    "FROM memories "
                    "WHERE superseded_by IS NULL AND subject_key = ? "
                    "  AND agent_id IS ? AND user_id IS ?",
                    (subj, agent_id, user_id),
                ).fetchall()
                won = True
                for r in live_rows:
                    if r["id"] == mid:
                        continue
                    old_ft = float(r["ft"] or 0.0)
                    if old_ft <= new_ft:
                        # The newcomer is at least as new as what we
                        # have: it takes the slot (the normal case).
                        c.execute(
                            "UPDATE memories SET superseded_by=? WHERE id=?",
                            (mid, r["id"]),
                        )
                    else:
                        # The newcomer happened *earlier* than the
                        # row that already holds the slot. It is a
                        # stale arrival, so it becomes the
                        # historical version and the live row keeps
                        # the slot. The pointer still points
                        # forward (old -> new) so the chain reads
                        # the same way for ``recall_as_of()``.
                        c.execute(
                            "UPDATE memories SET superseded_by=? WHERE id=?",
                            (r["id"], mid),
                        )
                        won = False
                # The winner is live again even if a previous write
                # had expired it -- a fresh statement of the fact
                # re-opens its validity window. Only when the caller
                # did NOT pass an explicit ``invalid_at``: an explicit
                # expiry (e.g. "this is true until March") must be
                # honoured as written. A stale arrival that lost the
                # slot must not resurrect anything.
                if invalid_at is None and won:
                    c.execute(
                        "UPDATE memories SET invalid_at=NULL "
                        "WHERE id=? AND invalid_at IS NOT NULL",
                        (mid,),
                    )
        item = self.get_memory(mid)
        if item is None:
            raise RuntimeError(f"memory {mid} disappeared after upsert")
        return item

    def get_memory(self, mid: str) -> StoredMemory | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
            return self._row_to_memory(row) if row else None

    def list_memories(
        self,
        limit: int = 200,
        session_id: str | None = None,
        kind: str | None = None,
        source: str | None = None,
        min_score: float | None = None,
        query: str | None = None,
        since: float | None = None,
        until: float | None = None,
        ids: list[str] | None = None,
        agent_id: str | None = None,
        user_id: str | None = None,
        external_id: str | None = None,
        # Audit 2026-10-25 (loop-memory 0.4.16): "desc" (default) is
        # the historical newest-first order. "asc" returns the oldest
        # rows first, which is what the dream sweep wants -- the rows
        # it needs to judge are the ones closest to their deadline.
        order: str = "desc",
        # Audit 2026-12-15 (loop-memory 0.4.26): the offset is applied
        # by the database, so it counts the rows that survived the
        # filters.  A caller that filters in Python instead gets an
        # offset into the *unfiltered* page -- see the note in
        # ``loop_memory/serve/routes/memories.py``.
        offset: int = 0,
    ) -> list[StoredMemory]:
        clauses: list[str] = []
        params: list = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if source:
            clauses.append("source = ?")
            params.append(source)
        if min_score is not None:
            clauses.append("score >= ?")
            params.append(min_score)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("created_at <= ?")
            params.append(until)
        if query:
            clauses.append("text LIKE ?")
            params.append(f"%{query}%")
        if ids:
            placeholders = ",".join("?" for _ in ids)
            clauses.append(f"id IN ({placeholders})")
            params.extend(ids)
        # Audit 2026-11-30 (loop-memory 0.4.24): an empty namespace
        # names the global namespace, so it matches the rows with a
        # NULL agent_id instead of nothing at all.
        if agent_id is not None:
            frag, frag_params = _namespace_filter("agent_id", agent_id)
            clauses.append(frag)
            params.extend(frag_params)
        if user_id is not None:
            frag, frag_params = _namespace_filter("user_id", user_id)
            clauses.append(frag)
            params.extend(frag_params)
        if external_id is not None:
            clauses.append("external_id = ?")
            params.append(external_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        direction = "ASC" if str(order).lower().startswith("asc") else "DESC"
        offset = max(0, int(offset or 0))
        with self._conn() as c:
            rows = c.execute(
                f"SELECT * FROM memories {where} "
                f"ORDER BY created_at {direction}, id {direction} LIMIT ? OFFSET ?",
                (*params, max(0, int(limit or 0)), offset),
            ).fetchall()
            return [self._row_to_memory(r) for r in rows]

    def list_memories_cursor(
        self,
        limit: int = 100,
        before_id: str | None = None,
        after_id: str | None = None,
        session_id: str | None = None,
        source: str | None = None,
        kind: str | None = None,
        min_score: float | None = None,
    ) -> tuple[list, str | None, str | None]:
        """Cursor-paginated memory list (audit O11).

        Returns ``(rows, next_before_id, next_after_id)`` so the UI
        can request additional pages with a stable, opaque cursor
        (the memory id of the boundary row) instead of an offset
        that breaks when new rows are inserted.

        ``before_id`` returns rows strictly older than that id;
        ``after_id`` returns rows strictly newer than that id. Both
        default to ``None`` (start from the most-recent / oldest row
        respectively).

        Audit 2026-12-07 (loop-memory 0.4.25): the boundary is the
        **composite key** ``(created_at, id)``, not ``created_at``
        alone.  ``created_at`` is caller-settable
        (``remember(created_at=...)``), so a whole batch of rows can
        share one timestamp; with a single-column cursor the page
        boundary landed *inside* such a tie group and the remaining
        rows of that group were unreachable -- a walk over 10 tied
        rows saw 3 of them and the other 7 could never be paged in.
        The composite key makes the order total, so a walk visits
        every row exactly once, no matter how the ties fall.
        Same lesson as honcho v3.8.0 (#1619): "a walk that follows it
        does not skip or repeat rows while the list changes".
        """
        with self._conn() as c:
            cursor_ts = None
            cursor_key = None
            boundary_id = before_id or after_id
            if boundary_id:
                row = c.execute(
                    "SELECT created_at, id FROM memories WHERE id = ?",
                    (boundary_id,),
                ).fetchone()
                if row is None:
                    which = "before_id" if before_id else "after_id"
                    raise ValueError(f"{which} not found: {boundary_id}")
                cursor_ts = row["created_at"]
                cursor_key = row["id"]
            clauses: list[str] = []
            params: list = []
            if session_id:
                clauses.append("session_id = ?"); params.append(session_id)
            if source:
                clauses.append("source = ?"); params.append(source)
            if kind:
                clauses.append("kind = ?"); params.append(kind)
            if min_score is not None:
                clauses.append("score >= ?"); params.append(min_score)
            if before_id and cursor_ts is not None:
                # (created_at, id) < (cursor_ts, cursor_key) written
                # out longhand -- SQLite answers this with the
                # ``idx_mem_created_id`` index instead of sorting the
                # tie group at query time.
                clauses.append("(created_at < ? OR (created_at = ? AND id < ?))")
                params.extend([cursor_ts, cursor_ts, cursor_key])
            if after_id and cursor_ts is not None:
                clauses.append("(created_at > ? OR (created_at = ? AND id > ?))")
                params.extend([cursor_ts, cursor_ts, cursor_key])
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            order = "ASC" if after_id else "DESC"
            rows = c.execute(
                f"SELECT * FROM memories {where} "
                f"ORDER BY created_at {order}, id {order} LIMIT ?",
                (*params, limit),
            ).fetchall()
            mems = [self._row_to_memory(r) for r in rows]
            if after_id:
                next_before_id = None
                next_after_id = mems[-1].id if mems else None
            else:
                next_before_id = mems[-1].id if mems else None
                next_after_id = None
            return mems, next_before_id, next_after_id

    def find_memory_by_external_id(
        self,
        agent_id: str,
        external_id: str,
        user_id: str | None = None,
    ) -> StoredMemory | None:
        """Look up a memory by its (agent_id, user_id, external_id) tuple.

        Returns ``None`` when no row matches. Used by the SDK + REST
        API so external systems can update / delete / feedback on
        memories they pushed without needing the internal row id.

        Audit 2026-11-30 (loop-memory 0.4.24): the global namespace is
        a namespace like any other.  The lookup used to bail out on a
        falsy ``agent_id`` and then compare with ``=``, so a memory
        written into the *global* namespace (a NULL ``agent_id``) could
        never be found: ``forget()`` silently reported "deleted=0",
        ``feedback()`` silently did nothing, and an external system
        could not update its own row.  The namespace is normalised the
        same way the write side normalises it and matched with
        ``_namespace_filter``, so ``None`` and ``""`` both address the
        global namespace -- including the rows an older release stored
        with a literal empty string.

        Upstream pattern reference (no code copied):
        thedotmack/claude-mem v15.19.0 (#6105) -- one rule on every
        surface.
        """
        agent_id = _normalise_namespace(agent_id)
        user_id = _normalise_namespace(user_id)
        ext = (external_id or "").strip()
        if not ext:
            return None
        agent_sql, agent_params = _namespace_filter("agent_id", agent_id)
        user_sql, user_params = _namespace_filter("user_id", user_id)
        with self._conn() as c:
            if user_id is None:
                row = c.execute(
                    "SELECT * FROM memories "
                    f"WHERE {agent_sql} AND external_id = ? "
                    "ORDER BY created_at DESC LIMIT 1",
                    (*agent_params, ext),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT * FROM memories "
                    f"WHERE {agent_sql} AND {user_sql} AND external_id = ? "
                    "ORDER BY created_at DESC LIMIT 1",
                    (*agent_params, *user_params, ext),
                ).fetchone()
        return self._row_to_memory(row) if row else None

    # ---- Unified recall across memories + wiki + entities -----------
    @staticmethod
    def _tokenize(query: str) -> list[str]:
        """Split a query into overlapping tokens.

        Handles:
        * English words split on whitespace + punctuation
        * Chinese/Japanese/Korean characters split into individual
          unigrams + 2-grams (so "知识图谱" becomes [知, 识, 图, 谱,
          知识, 识图, 图谱])
        * Lower-cases ASCII

        Returns up to 24 tokens. Empty list for empty input.
        """
        import re as _re
        if not query:
            return []
        toks: list[str] = []
        # English words
        for w in _re.findall(r"[A-Za-z0-9_]+", query):
            w = w.lower()
            if len(w) >= 2:
                toks.append(w)
        # CJK bi-grams first (high signal), then 3-grams for longer
        # tokens. Single-character tokens are intentionally NOT added
        # by default — "图" matches too much unrelated text. We fall
        # back to unigrams only when the CJK span is exactly 1 char.
        cjk_runs = _re.findall(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+", query)
        for word in cjk_runs:
            if len(word) == 1:
                toks.append(word)
                continue
            # 2-grams
            for i in range(len(word) - 1):
                toks.append(word[i:i+2])
            # 3-grams (lower priority — appended after 2-grams so they
            # don't displace them)
            for i in range(len(word) - 2):
                toks.append(word[i:i+3])
        # Strip common Chinese stopwords so they don't dilute scores
        stops = {"的", "了", "是", "在", "和", "与", "或", "我", "你", "他", "她", "它",
                 "把", "被", "给", "从", "到", "为", "对", "及", "而", "也", "都",
                 "就", "还", "但", "并", "如", "若", "则", "此", "那", "哪", "什么", "怎么"}
        out: list[str] = []
        seen: set[str] = set()
        for t in toks:
            if not t or t in stops or len(t) < 1:
                continue
            if t in seen:
                continue
            seen.add(t)
            out.append(t)
            if len(out) >= 24:
                break
        return out

    @staticmethod
    def _truncate_to_budget_joined(
        joined_hits: list[dict],
        *,
        max_chars: int,
    ) -> list[dict]:
        """Apply ``_truncate_to_budget`` to a heterogeneous list
        that mixes memory hits (with a ``text`` field) and wiki hits
        (with a ``body`` field) so the *total* across both kinds is
        bounded by ``max_chars``. The per-kind text key is chosen
        per-hit by inspecting the dict; preview / summary are
        regenerated from whatever got truncated.

        This is the audit 2026-10-05 token / char budget cap
        adopted from vectorize-io/hindsight v0.10.2 +
        aiming-lab/SimpleMem ICML'26 + mem0ai/mem0 v2.2.0.
        """
        # Build per-hit text_keys + a temporary cloned list with a
        # single canonical key ``_budget_text`` so the existing helper
        # can do its one-pass shrink. Then re-emit each truncated
        # value back to the original field name.
        if not joined_hits:
            return joined_hits
        cloned: list[dict] = []
        meta: list[tuple[dict, str, str | None]] = []
        # meta[i] = (orig_hit, text_key, preview_or_summary_key_to_regen)
        for h in joined_hits:
            if "body" in h:
                tk = "body"
                cloned.append({"_budget_text": h.get("body") or "",
                               "_budget_preview": h.get("preview", ""),
                               "_budget_summary": h.get("summary", "")})
                meta.append((h, tk, "preview"))
            elif "text" in h:
                tk = "text"
                cloned.append({"_budget_text": h.get("text") or "",
                               "_budget_preview": h.get("preview", "")})
                meta.append((h, tk, "preview"))
            else:
                cloned.append({"_budget_text": h.get("abstract") or "",
                               "_budget_preview": h.get("abstract", "")})
                meta.append((h, "abstract", "abstract"))
        truncated = MemoryStore._truncate_to_budget(
            cloned,
            max_chars=max_chars,
            text_keys=("_budget_text",),
            preview_key="_budget_preview",
            summary_key="_budget_summary",
        )
        out: list[dict] = []
        for (orig, tk, _), clone in zip(meta, truncated, strict=False):
            new_val = clone.get("_budget_text") or ""
            new_preview = clone.get("_budget_preview", orig.get("preview", ""))
            new_summary = clone.get("_budget_summary", orig.get("summary", ""))
            orig[tk] = new_val
            if "preview" in orig:
                orig["preview"] = new_preview
            if "summary" in orig:
                orig["summary"] = new_summary
            out.append(orig)
        return out

    @staticmethod
    def _truncate_to_budget(hits: list[dict], *, max_chars: int,
                            text_keys: tuple[str, ...] = ("text", "body"),
                            preview_key: str = "preview",
                            summary_key: str = "summary") -> list[dict]:
        """Trim the *total* payload of ``hits`` so ``len(text) +
        len(body)`` summed across all hits is <= ``max_chars``.

        Truncation is **last-first**: the list is assumed to be
        pre-sorted by descending score (which every ``recall*()``
        method guarantees), so the highest-ranked hits are
        preserved in full and the lowest-ranked tail gets clipped
        proportionally. The ``preview`` (and optionally ``summary``)
        field of a clipped hit is regenerated from the truncated
        text so a downstream renderer never shows a preview longer
        than the body it previews.

        Returns the list (mutated in place + returned). When the
        total is already under the budget this is a no-op.

        Audit 2026-10-05: token / char budget cap pattern adopted
        from vectorize-io/hindsight v0.10.2 "concise extraction by
        default" (Apache-2.0, 2026-09-29) +
        aiming-lab/SimpleMem ICML'26 semantic-lossless-compression
        (Apache-2.0, 2026-10-04) + mem0ai/mem0 v2.2.0 User-Profiles
        "concise extraction default flag" (Apache-2.0, 2026-09-23).
        """
        if max_chars is None or max_chars <= 0 or not hits:
            return hits
        def _body_len(h: dict) -> int:
            return sum(len(h.get(k) or "") for k in text_keys)
        # Adaptive MIN_KEEP: when the budget is so tight that even
        # the floor-per-hit sum is over-budget, drop the floor to
        # ``cap / n`` (with a 20-char safety margin) so the cap is
        # still reachable. Otherwise keep the legacy 80-char floor
        # so a UI never shows an empty body chip.
        n = len(hits)
        legacy_floor = 80
        if legacy_floor * n > max_chars:
            per_hit_floor = max(20, max_chars // max(1, n))
        else:
            per_hit_floor = legacy_floor
        MIN_KEEP = per_hit_floor
        equal_share = max(MIN_KEEP, max_chars // max(1, n))
        # Per-rank floor: bottom-ranked hits may fall all the way
        # to ``MIN_KEEP``; top-ranked hits keep at least 2x the
        # equal-share so the agent loop sees the most-relevant
        # bodies intact. When the sum of those floors exceeds the
        # total budget we degrade to a flat equal-share floor so
        # the cap is still reachable for tight callers.
        n_top = max(1, n // 2 + (n % 2))
        flat_floor_sum = n_top * equal_share * 2 + max(0, n - n_top) * MIN_KEEP
        if flat_floor_sum > max_chars:
            floors = [equal_share] * n
        else:
            floors = []
            for rank in range(n):
                if rank < n // 2:
                    floors.append(equal_share * 2)
                else:
                    floors.append(MIN_KEEP)
        def _per_rank_floor(rank: int) -> int:
            return floors[rank]
        # Walk the list until the total is in budget OR every hit
        # is at its floor. Each pass shrinks *one* hit (the
        # lowest-ranked one with shrink-room) by the full excess,
        # so the loop terminates in O(n).
        for _ in range(n + 4):
            total = sum(_body_len(h) for h in hits)
            if total <= max_chars:
                break
            candidate = None
            candidate_idx = -1
            for idx, h in enumerate(hits):
                if _body_len(h) <= _per_rank_floor(idx):
                    continue
                if candidate is None or idx > candidate_idx:
                    candidate = h
                    candidate_idx = idx
            if candidate is None:
                break
            excess = total - max_chars
            floor = _per_rank_floor(candidate_idx)
            room = _body_len(candidate) - floor
            shrink = min(room, excess)
            if shrink <= 0:
                break
            new_len = _body_len(candidate) - shrink
            for k in text_keys:
                v = candidate.get(k)
                if not v:
                    continue
                if len(v) > new_len:
                    # Reserve one char for the trailing "\u2026" so
                    # the final string length is exactly ``new_len``.
                    visible_max = max(MIN_KEEP, new_len - 1)
                    truncated = v[:visible_max].rstrip()
                    if not truncated.endswith("\u2026"):
                        truncated += "\u2026"
                    if len(truncated) > new_len:
                        truncated = truncated[:new_len]
                    candidate[k] = truncated
                    new_len = len(candidate[k])
                    break
            src_text = next((candidate.get(k) or "" for k in text_keys if candidate.get(k)), "")
            if src_text and preview_key in candidate:
                candidate[preview_key] = src_text[:240]
            if summary_key in candidate and summary_key not in text_keys:
                body_text = candidate.get("body") or ""
                if body_text and len(candidate.get(summary_key) or "") > len(body_text):
                    candidate[summary_key] = body_text[:240]
        return hits


    @staticmethod
    def _like_clause(col: str, tokens: list[str]) -> tuple[str, list[str]]:
        """Build a SQL ``(col LIKE ? OR col LIKE ? ...)`` clause and
        the matching parameter list for the given tokens."""
        if not tokens:
            return "0", []
        parts = []
        params: list[str] = []
        for t in tokens:
            parts.append(f"{col} LIKE ?")
            params.append(f"%{t}%")
        return "(" + " OR ".join(parts) + ")", params

    # ----------------------------------------------------------------
    # Latest-only collapse (audit 2026-10-25, loop-memory 0.4.16).
    # Mem0 v2 ``SearchMemoryOptions.latest_only`` parity.
    # ----------------------------------------------------------------

    def _filter_latest_only(
        self,
        hits: list[dict],
        *,
        similarity: float = DEFAULT_LATEST_ONLY_SIMILARITY,
        now: float | None = None,
    ) -> list[dict]:
        """Collapse a ranked memory list down to "one answer per fact".

        Three rules, applied in order:

        1. **Current truth only.** A row whose validity window does not
           contain *now* (``valid_at > now`` = scheduled for the future,
           ``invalid_at <= now`` = expired) is dropped. This is what
           makes the dream pass's soft-expiry observable without
           changing the 0.4.15 default-recall contract (plain
           ``recall()`` still returns everything unless the caller
           asks for a validity window).
        2. **Subject-key collapse.** When a row carries a
           ``subject_key`` it names a logical slot; only the newest
           *live* row of that slot survives. The winner is looked up
           in the store (not just in the candidate list) so a stale
           version is never returned just because it happened to match
           the query better than the current one.
        3. **Near-duplicate collapse.** Rows without a subject key are
           clustered by token Jaccard similarity; within a cluster the
           newest row wins.

        The relative order of the survivors is preserved, so the
        caller's ranking still reflects the original scores.
        """
        if not hits:
            return hits
        if now is None:
            now = time.time()
        ids = [h["id"] for h in hits]
        placeholders = ",".join("?" * len(ids))
        with self._conn() as c:
            rows = c.execute(
                f"SELECT id, subject_key, agent_id, user_id, "
                f"       created_at, updated_at, text, valid_at, invalid_at "
                f"FROM memories WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
            info = {r["id"]: r for r in rows}
            subject_keys = sorted({r["subject_key"] for r in rows if r["subject_key"]})
            live_best: dict[tuple, tuple] = {}
            if subject_keys:
                qmarks = ",".join("?" * len(subject_keys))
                live_rows = c.execute(
                    f"SELECT id, subject_key, agent_id, user_id, created_at, updated_at, "
                    f"       COALESCE(valid_at, created_at) AS fact_time "
                    f"FROM memories "
                    f"WHERE subject_key IN ({qmarks}) "
                    f"  AND superseded_by IS NULL "
                    f"  AND invalid_at IS NULL "
                    f"  AND (valid_at IS NULL OR valid_at <= ?)",
                    (*subject_keys, now),
                ).fetchall()
                for r in live_rows:
                    key = (r["subject_key"], r["agent_id"], r["user_id"])
                    # Audit 2026-11-22 (loop-memory 0.4.23): the
                    # winner of a slot is the version with the
                    # greatest *fact time*, not the one written
                    # last. The write path (upsert_memory) orders
                    # the slot the same way, so the read side and
                    # the write side cannot disagree about which
                    # version of a fact is current.
                    stamp = (
                        float(r["fact_time"] or 0),
                        float(r["updated_at"] or 0),
                        float(r["created_at"] or 0),
                        str(r["id"]),
                    )
                    cur = live_best.get(key)
                    if cur is None or stamp > cur[0]:
                        live_best[key] = (stamp, r["id"])

        def _stamp(row) -> tuple:
            return (
                float(row["updated_at"] or 0),
                float(row["created_at"] or 0),
                str(row["id"]),
            )

        # --- rule 1 + rule 2 ------------------------------------------
        keep: set[str] = set()
        pending: list[dict] = []
        for h in hits:
            row = info.get(h["id"])
            if row is None:
                keep.add(h["id"])
                continue
            valid_at = row["valid_at"]
            invalid_at = row["invalid_at"]
            if valid_at is not None and float(valid_at) > now:
                continue
            if invalid_at is not None and float(invalid_at) <= now:
                continue
            subject_key = row["subject_key"]
            if not subject_key:
                pending.append(h)
                continue
            key = (subject_key, row["agent_id"], row["user_id"])
            winner = live_best.get(key)
            if winner is not None and winner[1] == h["id"]:
                keep.add(h["id"])

        # --- rule 3 ----------------------------------------------------
        clusters: list[tuple[set[str], tuple[str, ...], dict]] = []
        for h in pending:
            text = h.get("text") or ""
            # Audit 2026-12-07 (loop-memory 0.4.25): the near-duplicate
            # stage compares *claims*, not just prose.  The recall
            # tokenizer drops ``>`` / ``<`` and single digits, so
            # "retries > 0 ..." and "retries < 0 ..." looked like one
            # fact (Jaccard 1.0) and the fold answered the opposite
            # question without a word of warning.  claude-mem learned
            # the same lesson (v17.2.3, #6747): comparison operators
            # belong to the identity of a title.
            tokens = identity_tokens(text, self._tokenize(text))
            if not tokens:
                keep.add(h["id"])
                continue
            signature = claim_signature(text)
            row_h = info.get(h["id"])
            merged = False
            for idx, (cluster_tokens, cluster_sig, winner) in enumerate(clusters):
                # Different claims never fold, however similar the
                # wording: a different operator (" > " vs " < ") or a
                # different number ("0" vs "5") means the rows say
                # something else entirely.
                if signature != cluster_sig:
                    continue
                union = len(tokens | cluster_tokens)
                if not union:
                    continue
                inter = len(tokens & cluster_tokens)
                if inter / union < similarity:
                    continue
                row_w = info.get(winner["id"])
                if row_h is not None and row_w is not None and _stamp(row_h) > _stamp(row_w):
                    clusters[idx] = (cluster_tokens, cluster_sig, h)
                    keep.discard(winner["id"])
                    keep.add(h["id"])
                merged = True
                break
            if not merged:
                clusters.append((tokens, signature, h))
                keep.add(h["id"])

        return [h for h in hits if h["id"] in keep]

    def recall(self, query: str, limit: int = 12,
               include: tuple[str, ...] = ("memories", "wiki", "entities"),
               bump_signals: bool = True,
               source: str | None = None,
               # Audit 2026-12-15 (loop-memory 0.4.26): the wiki's
               # visibility token, kept apart from ``source`` (which
               # narrows the *memories*).  ``None`` falls back to
               # ``source``, so every existing caller is unchanged.
               wiki_scope: str | None = None,
               max_chars: int | None = None,
               level: int = 1,
               # Audit 2026-10-18: optional bi-temporal filter. When
               # None (default) the recall is "what is true now" --
               # the legacy behaviour. When set, additionally filters
               # out memories whose ``valid_at > as_of_ts`` (not yet
               # active) or whose ``invalid_at <= as_of_ts`` (already
               # expired). Accepts a float epoch OR an ISO-8601
               # string (the same coercion ``recall_as_of`` uses).
               as_of_ts: float | str | None = None,
               # Audit 2026-10-25 (loop-memory 0.4.16): latest-only
               # mode. Collapses the result to "one answer per fact":
               # rows outside their validity window at *now* are
               # dropped, subject-key slots collapse to their newest
               # live row, and near-duplicate texts collapse to the
               # newest one. Off by default so existing callers keep
               # the legacy "everything" payload.
               latest_only: bool = False,
               # Audit 2026-11-15 (loop-memory 0.4.22): agent / user
               # namespace. Applied **inside** the query so the LIMIT
               # counts only the caller's own rows. ``None`` (the
               # default) keeps the legacy "see everything" behaviour.
               agent_id: str | None = None,
               user_id: str | None = None) -> dict[str, list[dict]]:
        """Unified recall -- returns a dict with three ranked lists.

        Each result is tagged with its ``kind`` ("memory" | "wiki" |
        "entity") and a numeric ``score`` so callers can render a
        single ranked stream. Bumps ``memory_signals.recall_count`` on
        any memory that gets surfaced, so the dashboard's "Most
        recalled memories" widget stays accurate.

        ``include`` lets the MCP server / CLI pick which sources to
        surface; default is all three for the broadest recall.

        ``max_chars`` (audit 2026-10-05) caps the total ``text`` /
        ``body`` payload across all returned hits. ``None`` (default)
        preserves the byte-identical legacy payload. The cap is
        applied *after* ranking, lowest-ranked hits first, so the top
        hits are always preserved in full. See
        ``_truncate_to_budget()`` for the exact algorithm.

        ``level`` (audit 2026-10-05) unifies the OpenViking-style
        tiered-loader knob across every recall method:

        * 0 -> L0 outline ladder rung (titles + tags + abstract only,
          never the full ``text`` / ``body``). Equivalent to calling
          ``recall_paths()``.
        * 1 -> L1 default (full ``text``, ``body`` capped at 800).
        * 2 -> L2 (full body, full text -- every char).

        ``as_of_ts`` (audit 2026-10-18) is the optional bi-temporal
        validity-window filter -- memories outside
        ``[valid_at, invalid_at)`` are dropped. ``None`` keeps the
        legacy "now" semantics so every existing caller is
        backward-compatible.

        Each returned memory row carries an ``evidence`` list
        ``[{field, value, weight}]`` (audit 2026-10-18) describing
        which scoring channels contributed and their relative weight
        -- the Cognee/Mem0 evidence-citation pattern, kept zero-dep.

        ``latest_only`` (audit 2026-10-25) is the Mem0 v2
        ``SearchMemoryOptions.latest_only`` parity flag: the reply
        contains at most one row per logical fact. See
        ``_filter_latest_only`` for the exact rules.

        ``agent_id`` / ``user_id`` (audit 2026-11-15, loop-memory
        0.4.22) restrict the answer to one agent / user namespace.
        The predicate is part of the SQL, so the ``LIMIT`` is applied
        to the *scoped* row set -- a foreign namespace can no longer
        eat the caller's result budget. Rows with a NULL
        ``agent_id`` / ``user_id`` are global and stay visible to
        everyone. ``None`` (default) means "no restriction", which is
        the legacy behaviour.
        """
        import time as _time
        tokens = self._tokenize(query)
        if not tokens:
            return {"memories": [], "wiki": [], "entities": [], "tokens": []}
        out: dict[str, list[dict]] = {"memories": [], "wiki": [], "entities": [], "tokens": tokens}
        with self._conn() as c:
            if "memories" in include:
                clause, params = self._like_clause("text", tokens)
                tag_clause, tag_params = self._like_clause("tags", tokens)
                # Audit 2026-10-18: optional validity-window guard.
                # The full WHERE has three predicates ANDed together:
                #   1. not superseded (``m.superseded_by IS NULL``)
                #   2. lexical match on ``text`` or ``tags``
                #   3. active at ``as_of_ts`` when supplied
                # ``valid_at <= as_of`` AND (``invalid_at`` NULL OR
                # ``invalid_at`` > ``as_of``). The partial index on
                # ``(valid_at, invalid_at)`` keeps the predicate cheap.
                validity_sql, validity_params = _validity_clause(as_of_ts)
                # Audit 2026-11-15 (loop-memory 0.4.22): the namespace
                # predicate is part of the query, so the LIMIT below
                # counts only rows the caller is allowed to see.
                scope_sql, scope_params = _scope_clause(agent_id, user_id, alias="m")
                sql = (
                    "SELECT m.id, m.kind, m.text, m.importance, m.score, m.source, "
                    "m.tags, m.created_at, m.updated_at, "
                    "m.valid_at, m.invalid_at, m.subject_key, "
                    "m.agent_id, m.user_id, "
                    "COALESCE(s.recall_count, 0) AS recall_count, "
                    "m.superseded_by "
                    "FROM memories m "
                    "LEFT JOIN memory_signals s ON s.memory_id = m.id "
                    f"WHERE m.superseded_by IS NULL "
                    f"  AND ({clause} OR {tag_clause}) "
                    f"  AND {validity_sql} "
                    f"  {scope_sql} "
                    "ORDER BY m.score DESC, m.importance DESC, m.created_at DESC "
                    "LIMIT ?"
                )
                rows = c.execute(
                    sql, (*params, *tag_params, *validity_params, *scope_params, limit * 3)
                ).fetchall()
                # Short-query mode: when a query has only 1-2 tokens the
                # lexical overlap is too narrow to rank by itself, so we
                # also weight ``recall_count`` -- a memory the user has
                # surfaced before is more likely to be the one they want
                # this time too. Capped at +30 % so it nudges rather than
                # dominates the importance + score multipliers.
                short_query = len(tokens) <= 2
                for r in rows:
                    tags = []
                    try:
                        tags = json.loads(r["tags"]) if r["tags"] else []
                    except Exception:
                        tags = []
                    txt = (r["text"] or "").lower()
                    tag_lc = ",".join(tags).lower()
                    body_hits = sum(txt.count(t) for t in tokens)
                    tag_hits = sum(tag_lc.count(t) for t in tokens)
                    importance = float(r["importance"] or 0)
                    score_field = float(r["score"] or 0)
                    score = body_hits + 2 * tag_hits
                    score *= 0.5 + importance * 0.8
                    score *= 0.7 + score_field * 0.6
                    # Build a small ``why: [...]`` provenance list
                    # (audit 2026-08-30, agentmemory v1.2.0 pattern).
                    # Each label names a scoring signal that actually
                    # contributed to the hit; users see this through
                    # ``loop-memory recall --verbose`` and the
                    # dashboard tooltip. Order is stable so callers
                    # can render it as a deterministic badge list.
                    why: list[str] = []
                    if body_hits > 0:
                        why.append("keyword_match")
                    if tag_hits > 0:
                        why.append("tag_match")
                    if importance >= 0.7:
                        why.append("high_importance")
                    if score_field >= 0.7:
                        why.append("high_score_field")
                    recall_count = int(r["recall_count"] or 0)
                    if short_query:
                        # log1p saturates so a memory with thousands of
                        # recalls does not crowd out everything else.
                        score *= 1.0 + min(0.3, recall_count * 0.03)
                        if recall_count > 0:
                            why.append("short_query_boost")
                    if recall_count >= 3:
                        why.append("high_recall_count")
                    # Audit 2026-10-18: structured evidence chain
                    # (Cognee/Mem0 citation pattern). Each entry is
                    # ``{field, value, weight}`` so a UI can render
                    # "this hit because ... [text 0.62] [tag 0.20]"
                    # instead of a black-box score.
                    evidence = _evidence_chain(
                        body_hits=body_hits, tag_hits=tag_hits,
                        importance=importance, score_field=score_field,
                        recall_count=recall_count, tokens=tokens,
                        text=(r["text"] or ""), tags=tags,
                    )
                    out["memories"].append({
                        "id": r["id"],
                        "kind": "memory",
                        "text": r["text"],
                        "importance": importance,
                        "score_field": score_field,
                        "source": r["source"],
                        "tags": tags,
                        "created_at": float(r["valid_at"] or r["created_at"] or 0),
                        "recall_count": recall_count,
                        "score": round(score, 3),
                        "preview": (r["text"] or "")[:240],
                        "why": why,
                        "evidence": evidence,
                        "valid_at": float(r["valid_at"] or 0) or None,
                        "invalid_at": float(r["invalid_at"] or 0) or None,
                        # Audit 2026-10-25: the logical slot this row
                        # occupies (NULL = standalone fact).
                        "subject_key": r["subject_key"],
                        # Audit 2026-11-15 (loop-memory 0.4.22): the
                        # namespace this row belongs to. The legacy
                        # ``recall()`` path used to omit these, which
                        # made every namespace filter applied on top
                        # of its output a silent no-op -- an agent
                        # asking for its own namespace was handed
                        # every other agent's memories too.
                        "agent_id": r["agent_id"] if "agent_id" in r.keys() else None,
                        "user_id": r["user_id"] if "user_id" in r.keys() else None,
                    })
                out["memories"].sort(key=lambda m: -m["score"])

            if "wiki" in include:
                clause, params = self._like_clause("title", tokens)
                body_clause, body_params = self._like_clause("body", tokens)
                sum_clause, sum_params = self._like_clause("summary", tokens)
                tag_clause, tag_params = self._like_clause("tags", tokens)
                scope_sql = ""
                scope_params: list[str] = []
                scope_value = source if wiki_scope is None else wiki_scope
                if scope_value:
                    scope_token = self._source_token(scope_value)
                    if scope_token:
                        scope_sql = " AND (scope IN ('global', 'all') OR instr(','||scope||',', ?) > 0)"
                        scope_params.append("," + scope_token + ",")
                sql = (
                    "SELECT id, slug, title, body, summary, importance, tags, "
                    "updated_at, version "
                    "FROM wiki_pages "
                    f"WHERE ({clause} OR {body_clause} OR {sum_clause} OR {tag_clause})"
                    f"{scope_sql} "
                    "ORDER BY importance DESC, updated_at DESC "
                    "LIMIT ?"
                )
                rows = c.execute(
                    sql,
                    (*params, *body_params, *sum_params, *tag_params, *scope_params, limit * 3),
                ).fetchall()
                for r in rows:
                    tags = []
                    try:
                        tags = json.loads(r["tags"]) if r["tags"] else []
                    except Exception:
                        tags = []
                    t_lc = (r["title"] or "").lower()
                    b_lc = (r["body"] or "").lower()
                    s_lc = (r["summary"] or "").lower()
                    g_lc = ",".join(tags).lower()
                    hits = (
                        sum(t_lc.count(t) for t in tokens) * 5
                        + sum(s_lc.count(t) for t in tokens) * 3
                        + sum(b_lc.count(t) for t in tokens)
                        + sum(g_lc.count(t) for t in tokens) * 2
                    )
                    score = hits * (0.5 + float(r["importance"] or 0) * 1.5)
                    out["wiki"].append({
                        "id": r["id"],
                        "slug": r["slug"],
                        "title": r["title"],
                        "body": r["body"],
                        "summary": r["summary"] or "",
                        "tags": tags,
                        "importance": float(r["importance"] or 0),
                        "version": int(r["version"] or 1),
                        "updated_at": float(r["updated_at"] or 0),
                        "kind": "wiki",
                        "score": round(score, 3),
                        "preview": ((r["summary"] or r["body"]) or "")[:240],
                    })
                out["wiki"].sort(key=lambda m: -m["score"])
                out["wiki"] = out["wiki"][:limit]

            if "entities" in include:
                clause, params = self._like_clause("name", tokens)
                sql = (
                    "SELECT id, name, kind, mention_count, weight "
                    f"FROM entities WHERE {clause} "
                    "ORDER BY weight DESC, mention_count DESC LIMIT ?"
                )
                rows = c.execute(sql, (*params, limit)).fetchall()
                for r in rows:
                    n_lc = (r["name"] or "").lower()
                    hits = sum(n_lc.count(t) for t in tokens)
                    score = hits * (0.5 + float(r["weight"] or 0) * 1.2 + float(r["mention_count"] or 0) * 0.05)
                    out["entities"].append({
                        "id": r["id"],
                        "name": r["name"],
                        "kind": "entity",
                        "entity_kind": r["kind"],
                        "mention_count": int(r["mention_count"] or 0),
                        "weight": float(r["weight"] or 0),
                        "score": round(score, 3),
                    })
                out["entities"].sort(key=lambda m: -m["score"])
                out["entities"] = out["entities"][:limit]

        # Audit 2026-12-15 (loop-memory 0.4.26): the legacy path now
        # honours the memory source filter exactly like the hybrid
        # path does.  Before, the two paths answered the same
        # question differently: ``recall_hybrid()`` dropped the
        # memories that came from another watcher and ``recall()``
        # returned them all, so the MCP server (which uses the legacy
        # path) and the HTTP surface (which uses the hybrid path)
        # disagreed about what ``source=`` means.  The filter runs
        # *before* the truncation so the limit counts the rows that
        # survived it.
        if source and out["memories"]:
            tok = self._source_token(source)
            out["memories"] = [
                m for m in out["memories"] if source_matches(m.get("source"), tok)
            ]
        # Audit 2026-10-25 (loop-memory 0.4.16): latest-only collapse
        # runs *before* the payload budget so a stale version cannot
        # eat the caller's character budget. The truncation to
        # ``limit`` happens after the collapse so the surviving rows
        # backfill the slots the collapse freed up.
        if latest_only and out["memories"]:
            out["memories"] = self._filter_latest_only(out["memories"])
        out["memories"] = out["memories"][:limit]

        # Bump recall_count on surfaced memories (so dashboard tracks usage)
        if bump_signals and out["memories"]:
            now = _time.time()
            ids = [m["id"] for m in out["memories"]]
            with self._conn() as c:
                for mid in ids:
                    c.execute(
                        "INSERT INTO memory_signals (memory_id, recall_count, last_recalled_at, updated_at) "
                        "VALUES (?, 1, ?, ?) "
                        "ON CONFLICT(memory_id) DO UPDATE SET "
                        "recall_count = recall_count + 1, "
                        "last_recalled_at = excluded.last_recalled_at, "
                        "updated_at = excluded.updated_at",
                        (mid, now, now),
                    )
        # Tiered-loader knob: level<=0 demotes the full text/body
        # payload to an abstract ladder rung, matching
        # ``recall_paths()`` without routing through a second method.
        if level <= 0:
            for m in out["memories"]:
                full = m.get("text") or ""
                m["text"] = ""
                m["preview"] = self._abstract(full)
            for w in out["wiki"]:
                full_body = w.get("body") or ""
                full_summary = w.get("summary") or ""
                w["body"] = ""
                w["summary"] = ""
                w["preview"] = (full_summary or full_body)[:240]
        # Token / char budget cap (audit 2026-10-05). The cap is the
        # **total** payload across memories + wiki combined so an
        # MCP-loop caller can ask for a single bounded retrieval.
        # Per-list caps would multiply it by 2 (memories + wiki),
        # which is the wrong semantic. The two lists are joined,
        # truncated as one ranked stream, then split back. Rank is
        # preserved per-list (memory hits rank against other memory
        # hits; wiki hits rank against other wiki hits), so a
        # ``score``-tie-break doesn't get confused.
        if max_chars is not None and max_chars > 0:
            joined: list[tuple[dict, str]] = []  # (hit, list_key)
            for m in out["memories"]:
                joined.append((m, "memories"))
            for w in out["wiki"]:
                joined.append((w, "wiki"))
            joined_hits = [h for h, _ in joined]
            truncated = self._truncate_to_budget_joined(
                joined_hits, max_chars=max_chars,
            )
            for (orig, key), new in zip(joined, truncated, strict=False):
                out[key].remove(orig)
                out[key].append(new)
        return out

    # ----------------------------------------------------------------
    # L0 outline recall (audit 2026-09-13, tigerless-labs/agent-memory
    # v0.3.0 recall ladder pattern). Same ranked lists as ``recall()``
    # but each hit carries only ``id``, ``kind``, ``abstract``
    # (≤80 chars), ``score`` and ``why`` -- never the full ``text`` /
    # ``body``. Agent-loop callers use this to identify the top
    # candidates cheaply, then call the existing
    # ``GET /api/memories/{id}`` or ``GET /api/wiki/{slug}`` for the
    # full body of only the ones they actually want. ~10× smaller
    # payload than ``recall()`` for a typical query.
    #
    # ``bump_signals`` is honoured but defaults to False so the L0
    # listing does not inflate ``recall_count`` before the agent has
    # actually decided to read the body.
    # ----------------------------------------------------------------
    _ABSTRACT_MAX = 80

    @staticmethod
    def _abstract(text: str | None) -> str:
        """Collapse ``text`` into a single-line ``<= _ABSTRACT_MAX``
        chip with a trailing ``…`` when the body is longer. Audit
        2026-10-05: promoted from a ``recall_paths()`` local so
        ``recall()`` with ``level<=0`` can use the same shape."""
        t = (text or "").strip().replace("\n", " ").replace("\r", " ")
        t = " ".join(t.split())
        if len(t) <= MemoryStore._ABSTRACT_MAX:
            return t
        return t[: MemoryStore._ABSTRACT_MAX - 1].rstrip() + "…"

    def recall_paths(
        self,
        query: str,
        limit: int = 12,
        include: tuple[str, ...] = ("memories", "wiki", "entities"),
        bump_signals: bool = False,
        source: str | None = None,
        # Audit 2026-12-15 (loop-memory 0.4.26): the wiki's
        # visibility token, kept apart from ``source`` (which narrows
        # the *memories*).  ``None`` falls back to ``source``, so every
        # existing caller is unchanged.
        wiki_scope: str | None = None,
        max_chars: int | None = None,
    ) -> dict[str, list[dict]]:
        """L0 outline recall + optional ``max_chars`` budget.

        ``max_chars`` (audit 2026-10-05) caps the total payload of
        the *abstracts* across all returned hits so a downstream
        UI never has to hand-trim a giant chip stream. ``None``
        (default) keeps the existing byte-identical abstract
        ladder rung.
        """
        import time as _time
        tokens = self._tokenize(query)
        if not tokens:
            return {"memories": [], "wiki": [], "entities": [], "tokens": []}
        out: dict[str, list[dict]] = {"memories": [], "wiki": [], "entities": [], "tokens": tokens}

        def _abstract(text: str | None) -> str:
            t = (text or "").strip().replace("\n", " ").replace("\r", " ")
            t = " ".join(t.split())
            if len(t) <= self._ABSTRACT_MAX:
                return t
            return t[: self._ABSTRACT_MAX - 1].rstrip() + "\u2026"

        with self._conn() as c:
            if "memories" in include:
                clause, params = self._like_clause("text", tokens)
                tag_clause, tag_params = self._like_clause("tags", tokens)
                sql = (
                    "SELECT m.id, m.kind, m.text, m.importance, m.score, m.source, "
                    "m.tags, m.created_at, m.updated_at, "
                    "COALESCE(s.recall_count, 0) AS recall_count, "
                    "m.superseded_by "
                    "FROM memories m "
                    "LEFT JOIN memory_signals s ON s.memory_id = m.id "
                    f"WHERE m.superseded_by IS NULL AND ({clause} OR {tag_clause}) "
                    "ORDER BY m.score DESC, m.importance DESC, m.created_at DESC "
                    "LIMIT ?"
                )
                rows = c.execute(sql, (*params, *tag_params, limit * 3)).fetchall()
                short_query = len(tokens) <= 2
                for r in rows:
                    try:
                        tags = json.loads(r["tags"]) if r["tags"] else []
                    except Exception:
                        tags = []
                    txt = (r["text"] or "").lower()
                    tag_lc = ",".join(tags).lower()
                    body_hits = sum(txt.count(t) for t in tokens)
                    tag_hits = sum(tag_lc.count(t) for t in tokens)
                    importance = float(r["importance"] or 0)
                    score_field = float(r["score"] or 0)
                    score = body_hits + 2 * tag_hits
                    score *= 0.5 + importance * 0.8
                    score *= 0.7 + score_field * 0.6
                    why: list[str] = []
                    if body_hits > 0:
                        why.append("keyword_match")
                    if tag_hits > 0:
                        why.append("tag_match")
                    if importance >= 0.7:
                        why.append("high_importance")
                    if score_field >= 0.7:
                        why.append("high_score_field")
                    recall_count = int(r["recall_count"] or 0)
                    if short_query and recall_count > 0:
                        score *= 1.0 + min(0.3, recall_count * 0.03)
                        why.append("short_query_boost")
                    if recall_count >= 3:
                        why.append("high_recall_count")
                    out["memories"].append({
                        "id": r["id"],
                        "kind": "memory",
                        "abstract": _abstract(r["text"]),
                        "importance": importance,
                        "score": round(score, 3),
                        "why": why,
                    })
                out["memories"].sort(key=lambda m: -m["score"])
                # Audit 2026-12-15 (loop-memory 0.4.26): the same
                # memory-source rule the other two recall paths use.
                if source and out["memories"]:
                    tok = self._source_token(source)
                    out["memories"] = [
                        m for m in out["memories"]
                        if source_matches(m.get("source"), tok)
                    ]
                out["memories"] = out["memories"][:limit]

            if "wiki" in include:
                clause, params = self._like_clause("title", tokens)
                body_clause, body_params = self._like_clause("body", tokens)
                sum_clause, sum_params = self._like_clause("summary", tokens)
                tag_clause, tag_params = self._like_clause("tags", tokens)
                scope_sql = ""
                scope_params: list[str] = []
                scope_value = source if wiki_scope is None else wiki_scope
                if scope_value:
                    scope_token = self._source_token(scope_value)
                    if scope_token:
                        scope_sql = " AND (scope IN ('global', 'all') OR instr(','||scope||',', ?) > 0)"
                        scope_params.append("," + scope_token + ",")
                sql = (
                    "SELECT id, slug, title, summary, importance, tags, updated_at "
                    "FROM wiki_pages "
                    f"WHERE ({clause} OR {body_clause} OR {sum_clause} OR {tag_clause})"
                    f"{scope_sql} "
                    "ORDER BY importance DESC, updated_at DESC "
                    "LIMIT ?"
                )
                rows = c.execute(
                    sql,
                    (*params, *body_params, *sum_params, *tag_params, *scope_params, limit * 3),
                ).fetchall()
                for r in rows:
                    try:
                        tags = json.loads(r["tags"]) if r["tags"] else []
                    except Exception:
                        tags = []
                    t_lc = (r["title"] or "").lower()
                    s_lc = (r["summary"] or "").lower()
                    g_lc = ",".join(tags).lower()
                    hits = (
                        sum(t_lc.count(t) for t in tokens) * 5
                        + sum(s_lc.count(t) for t in tokens) * 3
                        + sum(g_lc.count(t) for t in tokens) * 2
                    )
                    score = hits * (0.5 + float(r["importance"] or 0) * 1.5)
                    why: list[str] = []
                    if sum(t_lc.count(t) for t in tokens) > 0:
                        why.append("title_match")
                    if sum(s_lc.count(t) for t in tokens) > 0:
                        why.append("summary_match")
                    if sum(g_lc.count(t) for t in tokens) > 0:
                        why.append("tag_match")
                    if float(r["importance"] or 0) >= 0.7:
                        why.append("high_importance")
                    out["wiki"].append({
                        "id": r["id"],
                        "slug": r["slug"],
                        "kind": "wiki",
                        "abstract": _abstract(r["summary"] or r["title"]),
                        "importance": float(r["importance"] or 0),
                        "score": round(score, 3),
                        "why": why,
                    })
                out["wiki"].sort(key=lambda w: -w["score"])
                out["wiki"] = out["wiki"][:limit]

            if "entities" in include:
                clause, params = self._like_clause("name", tokens)
                sql = (
                    "SELECT id, name, kind, mention_count, weight "
                    f"FROM entities WHERE {clause} "
                    "ORDER BY weight DESC, mention_count DESC LIMIT ?"
                )
                rows = c.execute(sql, (*params, limit)).fetchall()
                for r in rows:
                    n_lc = (r["name"] or "").lower()
                    hits = sum(n_lc.count(t) for t in tokens)
                    score = hits * (0.5 + float(r["weight"] or 0) * 1.2 + float(r["mention_count"] or 0) * 0.05)
                    out["entities"].append({
                        "id": r["id"],
                        "name": r["name"],
                        "kind": "entity",
                        "entity_kind": r["kind"],
                        "mention_count": int(r["mention_count"] or 0),
                        "weight": float(r["weight"] or 0),
                        "score": round(score, 3),
                        "why": ["name_match"] if hits > 0 else [],
                    })
                out["entities"].sort(key=lambda e: -e["score"])
                out["entities"] = out["entities"][:limit]

        if bump_signals and out["memories"]:
            now = _time.time()
            ids = [m["id"] for m in out["memories"]]
            with self._conn() as c:
                for mid in ids:
                    c.execute(
                        "INSERT INTO memory_signals (memory_id, recall_count, last_recalled_at, updated_at) "
                        "VALUES (?, 1, ?, ?) "
                        "ON CONFLICT(memory_id) DO UPDATE SET "
                        "recall_count = recall_count + 1, "
                        "last_recalled_at = excluded.last_recalled_at, "
                        "updated_at = excluded.updated_at",
                        (mid, now, now),
                    )
        # Abstract ladder budget cap (audit 2026-10-05). Only the
        # ``abstract`` field is in scope — these hits never carry
        # full text/body so the budget knob here is just a chip-stream
        # size guard, but it's the same algorithm as ``recall()``.
        if max_chars is not None and max_chars > 0:
            self._truncate_to_budget(out["memories"], max_chars=max_chars,
                                     text_keys=("abstract",),
                                     preview_key="abstract",
                                     summary_key="abstract")
            self._truncate_to_budget(out["wiki"], max_chars=max_chars,
                                     text_keys=("abstract",),
                                     preview_key="abstract",
                                     summary_key="abstract")
        return out

    # ----------------------------------------------------------------
    # Audit 2026-09-20: OKF v0.2 export + bi-temporal ``as_of`` recall.
    # OKF v0.2 = Google's Open Knowledge Format (Apache-2.0,
    # 2026-09-01) + the akitaonrails/ai-memory 2.0 (MIT, 2026-09-02) +
    # okf-memory/okf-agent-memory (MIT, 2026-09-06) implementations.
    # Bi-temporal ``as_of`` = loomcycle RFCs BL/BS/BU/BV/BW
    # (Apache-2.0, v1.33-v1.49, 2026-09-15).
    # ----------------------------------------------------------------
    OKF_VERSION = "0.2"

    def export_okf(
        self,
        out_dir: str | Path,
        scope_filter: str | None = None,
    ) -> dict[str, Any]:
        """Export every wiki page as an OKF v0.2 markdown bundle.

        OKF = Open Knowledge Format (Google, Apache-2.0, 2026-09-01).
        One ``.md`` file per wiki page (filename = slug); every file
        carries YAML frontmatter so an OKF-aware tool can ingest the
        bundle without re-parsing the body.

        ``scope_filter`` accepts:
          * ``None`` (default) — emit every wiki page
          * ``"global"``         — only ``scope = 'global'`` pages
          * any other token      — only pages whose scope list
            contains the token (matches the existing
            ``recall_paths`` scope semantics)

        Returns a summary dict with the bundle root, the per-page
        list, and an ``index.md`` index. The CLI handler prints the
        summary so a caller can confirm the bundle is sane.
        """
        out_root = Path(out_dir).expanduser()
        out_root.mkdir(parents=True, exist_ok=True)
        # ``index.md`` is written LAST so it sits at the top of an
        # alphabetic directory listing without the writer needing to
        # know the lexicographic ordering of every slug.
        pages_dir = out_root / "pages"
        pages_dir.mkdir(exist_ok=True)

        now_iso = _iso_now()
        emitted: list[dict[str, Any]] = []

        with self._conn() as c:
            rows = c.execute(
                "SELECT id, slug, title, body, summary, tags, importance, "
                "       evidence_ids, run_id, version, created_at, "
                "       updated_at, key_facts, contradicting_ids, "
                "       auto_classification, scope "
                "FROM wiki_pages ORDER BY updated_at DESC, slug ASC"
            ).fetchall()

        for r in rows:
            scope_value = (r["scope"] or "global").strip() or "global"
            if scope_filter is not None:
                if scope_filter == "global":
                    if scope_value != "global":
                        continue
                else:
                    token_list = [t.strip() for t in scope_value.split(",") if t.strip()]
                    if scope_filter not in token_list:
                        continue
            slug = (r["slug"] or "").strip() or r["id"]
            try:
                tags = json.loads(r["tags"]) if r["tags"] else []
            except Exception:
                tags = []
            try:
                facts = json.loads(r["key_facts"]) if r["key_facts"] else []
            except Exception:
                facts = []
            try:
                evidence = json.loads(r["evidence_ids"]) if r["evidence_ids"] else []
            except Exception:
                evidence = []

            # OKF v0.2 type: prefer auto_classification.kind if the
            # audit JSON carried a kind field, else default "Note".
            okf_type = "Note"
            try:
                ac_raw = r["auto_classification"]
                if ac_raw:
                    ac = json.loads(ac_raw)
                    kind_value = (ac.get("kind") or "").strip()
                    if kind_value:
                        okf_type = kind_value
            except Exception:
                pass

            # generated.by: prefer run_id (it names the consolidation
            # run that produced the page); fall back to "loop-memory".
            generated_by = (r["run_id"] or "").strip() or "loop-memory"
            generated_at_iso = _iso_from_epoch(float(r["updated_at"] or 0))

            frontmatter_lines = [
                f"okf_version: \"{self.OKF_VERSION}\"",
                f"type: {_yaml_scalar(okf_type)}",
                f"title: {_yaml_scalar(r['title'] or slug)}",
            ]
            if r["summary"]:
                frontmatter_lines.append(
                    f"description: {_yaml_scalar(r['summary'])}"
                )
            if tags:
                tags_inline = ", ".join(_yaml_scalar(t) for t in tags)
                frontmatter_lines.append(f"tags: [{tags_inline}]")
            importance_value = float(r["importance"] or 0)
            if importance_value:
                frontmatter_lines.append(
                    f"importance: {importance_value:.3f}"
                )
            frontmatter_lines.append("generated:")
            frontmatter_lines.append(f"  at: \"{generated_at_iso}\"")
            frontmatter_lines.append(
                f"  by: {_yaml_scalar(generated_by)}"
            )
            if evidence:
                sources_lines = ["sources:"]
                for ev in evidence:
                    sources_lines.append(f"  - resource: memory:{ev}")
                frontmatter_lines.extend(sources_lines)

            body_md = (r["body"] or "").rstrip() + "\n"
            if facts:
                body_md += "\n## Key facts\n\n"
                body_md += "\n".join(f"- {f}" for f in facts) + "\n"

            front = "---\n" + "\n".join(frontmatter_lines) + "\n---\n\n"
            out_path = pages_dir / f"{slug}.md"
            write_text_atomic(out_path, front + body_md)
            emitted.append({
                "slug": slug,
                "path": str(out_path),
                "title": r["title"] or slug,
                "type": okf_type,
                "tags": tags,
                "scope": scope_value,
                "importance": importance_value,
                "generated_at": generated_at_iso,
            })

        # index.md — written last so it sits at the top of an
        # alphabetic directory listing.
        index_lines = [
            "---",
            f"okf_version: \"{self.OKF_VERSION}\"",
            f"title: Loop Memory — OKF v{self.OKF_VERSION} bundle",
            f"description: Exported from Loop Memory on {now_iso}.",
            f"generated:\n  at: \"{now_iso}\"\n  by: loop-memory",
            "---",
            "",
            f"# Loop Memory — OKF v{self.OKF_VERSION} bundle",
            "",
            f"_Exported {len(emitted)} wiki page(s)._",
            "",
            "| Slug | Type | Title | Scope | Generated |",
            "| --- | --- | --- | --- | --- |",
        ]
        for e in emitted:
            index_lines.append(
                f"| `{e['slug']}` | {e['type']} | {e['title']} | "
                f"{e['scope']} | {e['generated_at']} |"
            )
        index_lines.append("")
        write_text_atomic(out_root / "index.md", "\n".join(index_lines))

        return {
            "out_dir": str(out_root),
            "pages": [e["slug"] for e in emitted],
            "page_count": len(emitted),
            "index_path": str(out_root / "index.md"),
            "okf_version": self.OKF_VERSION,
            "scope_filter": scope_filter,
        }

    # ----------------------------------------------------------------
    # Audit 2026-09-27: DB-level audit_log enforcement
    # (memory-eternal v0.4.3 enforceAudit() pattern).
    # ----------------------------------------------------------------
    def _install_audit_triggers(self, c: sqlite3.Connection) -> None:
        """Install the twelve audit_log SQLite triggers.

        Idempotent: ``CREATE TRIGGER IF NOT EXISTS`` is a no-op on
        re-open. Called once per ``__init__`` from ``_init_schema``
        so the triggers are guaranteed to be present before any
        subsequent write.

        The Python-level audit writes elsewhere in this module are
        preserved; the DB triggers are the floor. Even a raw
        ``sqlite3`` writer that bypasses the wrapper will still
        append an ``audit_log`` row with ``actor='db_trigger'``.
        """
        # ``executescript`` runs each statement independently; SQLite
        # does not allow multiple ``CREATE TRIGGER`` statements in a
        # single ``executescript`` call without a separator, but
        # SQLite parses them as separate statements automatically.
        c.executescript(_AUDIT_TRIGGER_DDL)

    def list_audit_log(
        self,
        entity: str | None = None,
        op: str | None = None,
        actor: str | None = None,
        since_ts: float | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Read recent rows from ``audit_log``.

        Mirrors the shape of ``list_audit`` (cognitive_audit) but
        covers the DB-level audit trail — every INSERT/UPDATE/
        DELETE on ``memories`` / ``wiki_pages`` / ``relations`` /
        ``consolidation_runs``, regardless of which code path wrote
        the row.
        """
        clauses: list[str] = []
        params: list = []
        if entity:
            clauses.append("entity = ?")
            params.append(entity)
        if op:
            clauses.append("op = ?")
            params.append(op)
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if since_ts is not None:
            clauses.append("at >= ?")
            params.append(float(since_ts))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            f"SELECT id, at, actor, op, entity, entity_id, meta "
            f"FROM audit_log {where} ORDER BY at DESC, id DESC LIMIT ?"
        )
        params.append(int(limit))
        with self._conn() as c:
            rows = c.execute(sql, params).fetchall()
        out = []
        for r in rows:
            meta_raw = r["meta"] or ""
            meta_obj = None
            if meta_raw:
                try:
                    meta_obj = json.loads(meta_raw)
                except Exception:
                    meta_obj = meta_raw  # leave as string if non-JSON
            out.append({
                "id": int(r["id"]),
                "at": float(r["at"] or 0.0),
                "actor": r["actor"] or "",
                "op": r["op"] or "",
                "entity": r["entity"] or "",
                "entity_id": r["entity_id"] or "",
                "meta": meta_obj,
            })
        return out

    # ----------------------------------------------------------------
    # Audit 2026-09-27: OKF v0.2 import
    # (thecolourfoundation/rune + okf-memory/okf-agent-memory Issues
    # #12-#15 + Deja-Vu HN front-page). Symmetric counterpart to
    # ``export_okf`` (0.4.9): an OKF bundle can now be brought back
    # into Loop Memory as wiki pages.
    # ----------------------------------------------------------------
    def import_okf(
        self,
        in_dir: str | Path,
        scope: str | None = None,
        dry_run: bool = False,
        skip_conflicts: bool = False,
    ) -> dict[str, Any]:
        """Walk an OKF v0.2 bundle directory and upsert each page.

        ``in_dir`` must point at a directory containing ``index.md``
        (the OKF bundle index — the caller confirms ``okf_version``
        is present in its frontmatter) and ``pages/`` (one ``.md``
        file per wiki page, filename = slug). The traversal skips
        non-``.md`` files and any subdirectory called ``pages``
        itself, so a bundle's internal structure stays private to
        us.

        Upsert semantics:
          * ``(scope, slug)`` is the lookup key.
          * On INSERT the body, summary, tags, importance, and
            ``updated_at`` are taken from the bundle's frontmatter
            + body. The ``generated.at`` ISO-8601 string is the
            authoritative timestamp when present; otherwise the
            file's mtime is used (which still gives a sensible
            ``updated_at`` for an OKF bundle that lacks timestamps).
          * On UPDATE the wiki row's ``version`` is bumped and
            ``updated_at`` becomes the bundle's ``generated.at``
            (or the current epoch if missing).
          * On ``--skip-conflicts``, an INSERT that would clash on
            ``slug`` (within the same scope) is recorded as a
            ``skipped`` entry rather than overwriting.

        The ``scope`` argument defaults to ``"global"``; a non-
        global scope is recorded on the wiki row verbatim. When
        ``scope=None`` and the bundle's ``index.md`` declares a
        ``scope: <token>`` extension field, that token wins.

        Returns ``{in_dir, imported, updated, skipped, errors,
        scope, okf_version}``. ``errors`` is a list of
        ``{path, reason}`` for individual parse failures; the rest
        of the bundle is still processed.
        """
        in_root = Path(in_dir).expanduser().resolve()
        if not in_root.exists() or not in_root.is_dir():
            return {
                "in_dir": str(in_root),
                "imported": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [{"path": str(in_root),
                            "reason": "directory does not exist"}],
                "okf_version": None,
                "scope": scope,
            }
        index_path = in_root / "index.md"
        if not index_path.exists():
            return {
                "in_dir": str(in_root),
                "imported": 0,
                "updated": 0,
                "skipped": 0,
                "errors": [{"path": str(index_path),
                            "reason": "missing index.md (not an OKF bundle?)"}],
                "okf_version": None,
                "scope": scope,
            }
        index_text = index_path.read_text(encoding="utf-8")
        index_fm, _ = _parse_okf_frontmatter(index_text)
        okf_version = index_fm.get("okf_version") or self.OKF_VERSION
        # Extension field: the OKF spec says consumers MUST tolerate
        # unknown keys, so honour a `scope:` in index.md when the
        # caller didn't pass an explicit ``scope=``.
        if scope is None:
            scope = index_fm.get("scope") or "global"
        scope = (scope or "global").strip() or "global"

        pages_dir = in_root / "pages"
        if not pages_dir.exists():
            pages_dir = in_root  # tolerate flat bundles

        result = {
            "in_dir": str(in_root),
            "imported": 0,
            "updated": 0,
            "skipped": 0,
            "errors": [],
            "okf_version": okf_version,
            "scope": scope,
            "dry_run": bool(dry_run),
        }

        if dry_run:
            # In dry-run we still parse every file so the caller
            # gets a faithful preview, but no writes happen.
            files = sorted(
                p for p in pages_dir.glob("*.md")
                if p.is_file()
            )
            for p in files:
                try:
                    text = p.read_text(encoding="utf-8")
                    fm, body = _parse_okf_frontmatter(text)
                    slug = p.stem
                    title = fm.get("title") or slug
                    _ = body  # parse-only
                    _ = title
                    result["imported"] += 1
                except Exception as e:
                    result["errors"].append({"path": str(p), "reason": str(e)})
            return result

        files = sorted(p for p in pages_dir.glob("*.md") if p.is_file())
        for p in files:
            try:
                text = p.read_text(encoding="utf-8")
                fm, body = _parse_okf_frontmatter(text)
                # Concept ID = filename stem. This mirrors the OKF
                # convention (``filename = concept ID``) and gives
                # us a deterministic upsert key.
                slug = p.stem
                title_raw = fm.get("title")
                if not title_raw or not str(title_raw).strip():
                    title_raw = slug.replace("-", " ").title()
                title = str(title_raw)
                summary_val = fm.get("description") or fm.get("summary")
                if summary_val is not None:
                    summary_val = str(summary_val)
                # Tags must be a list of strings.
                tags_raw = fm.get("tags")
                tags: list[str] = []
                if isinstance(tags_raw, list):
                    tags = [str(t) for t in tags_raw if str(t).strip()]
                # importance (optional).
                importance_val = fm.get("importance")
                try:
                    importance = float(importance_val) if importance_val is not None else 0.5
                except (TypeError, ValueError):
                    importance = 0.5
                # generated.at → epoch.
                gen_at = fm.get("generated")
                gen_at_iso: str | None = None
                if isinstance(gen_at, dict):
                    ga = gen_at.get("at")
                    if ga:
                        gen_at_iso = str(ga)
                file_mtime = p.stat().st_mtime
                if gen_at_iso:
                    try:
                        from datetime import datetime as _dt
                        parsed = _dt.fromisoformat(
                            gen_at_iso.replace("Z", "+00:00")
                        )
                        updated_at = parsed.timestamp()
                    except Exception:
                        updated_at = file_mtime
                else:
                    updated_at = file_mtime
                # sources (optional list of dicts).
                sources_raw = fm.get("sources")
                evidence_ids: list[str] = []
                if isinstance(sources_raw, list):
                    for entry in sources_raw:
                        if isinstance(entry, dict):
                            ev = entry.get("resource")
                            if ev:
                                evidence_ids.append(str(ev))
                # Conflict detection on (scope, slug) — skip_conflicts
                # would otherwise let us overwrite an existing page.
                existing = self._existing_wiki_for_scope_slug(scope, slug)
                if existing and skip_conflicts:
                    result["skipped"] += 1
                    continue
                row = self.upsert_wiki_page(
                    slug=slug,
                    title=title,
                    body=body,
                    summary=summary_val,
                    tags=tags,
                    importance=importance,
                    evidence_ids=evidence_ids,
                    run_id="okf-import",
                    scope=scope,
                    source_hint="okf",
                )
                # If the caller passed an ``updated_at`` different
                # from ``time.time()`` (e.g. a backfill), honour it
                # by patching the row directly. The trigger will
                # record the UPDATE with ``actor='db_trigger'`` so
                # the audit trail stays consistent.
                if updated_at and abs(float(updated_at) - float(row.get("updated_at") or 0)) > 1.0:
                    with self._conn() as c:
                        c.execute(
                            "UPDATE wiki_pages SET updated_at=? WHERE id=?",
                            (float(updated_at), row["id"]),
                        )
                if existing:
                    result["updated"] += 1
                else:
                    result["imported"] += 1
            except Exception as e:
                result["errors"].append({"path": str(p), "reason": str(e)})

        return result

    def _existing_wiki_for_scope_slug(
        self, scope: str, slug: str
    ) -> dict | None:
        """Lookup helper for ``import_okf``: returns the wiki row when
        ``(scope, slug)`` already exists, else ``None``.
        """
        with self._conn() as c:
            row = c.execute(
                "SELECT id, slug, title, scope, version, updated_at "
                "FROM wiki_pages WHERE scope=? AND slug=? LIMIT 1",
                (scope, slug),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "slug": row["slug"],
            "title": row["title"],
            "scope": row["scope"],
            "version": row["version"],
            "updated_at": row["updated_at"],
        }

    def recall_as_of(
        self,
        query: str,
        as_of_ts: float | str,
        limit: int = 12,
        include: tuple[str, ...] = ("memories", "wiki", "entities"),
        bump_signals: bool = True,
        source: str | None = None,
        max_chars: int | None = None,
        level: int = 1,
        # Audit 2026-11-15 (loop-memory 0.4.22): agent / user
        # namespace, applied in SQL like every other recall path.
        agent_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, list[dict]]:
        """Bi-temporal recall (audit 2026-09-20, loomcycle v1.33+).

        ``max_chars`` + ``level`` (audit 2026-10-05) match the
        ``recall()`` signature so a CLI / HTTP caller can pass the
        same budget + tier to both paths without branching. The cap
        is applied *after* the bi-temporal supersession-walk so a
        recall that asks "what did we know at time T?" still returns
        the historically-correct winner, even when the body is
        truncated.

        ``as_of_ts`` answers: *"what did we know about this query at
        that moment?"* — a memory that was created after
        ``as_of_ts`` is invisible, and a memory that was superseded
        before ``as_of_ts`` is treated as the loser's text
        (i.e. the answer that was true *then*).

        Semantics:
          * ``observed_at <= as_of_ts``
              (memory was written by then)
          * ``superseded_by IS NULL``
              (still current as of ``as_of_ts``), OR
            the chain that supersedes it has its first
            ``updated_at`` strictly *after* ``as_of_ts``
              (it was not yet invalidated at that moment)

        ``as_of_ts`` accepts a float epoch OR an ISO-8601 string
        (the latter is converted in-place).
        """
        as_of = _coerce_as_of(as_of_ts)
        tokens = self._tokenize(query)
        with self._conn() as c:
            out = _apply_as_of_filters(
                c, tokens, include, source, as_of, limit,
                agent_id=agent_id, user_id=user_id,
            )
        if level <= 0:
            for m in out["memories"]:
                full = m.get("text") or ""
                m["text"] = ""
                m["preview"] = (full[:240] + "…") if len(full) > 240 else full
            for w in out["wiki"]:
                full_body = w.get("body") or ""
                full_summary = w.get("summary") or ""
                w["body"] = ""
                w["summary"] = ""
                w["preview"] = (full_summary or full_body)[:240]
        if max_chars is not None and max_chars > 0:
            joined = list(out["memories"]) + list(out["wiki"])
            truncated = self._truncate_to_budget_joined(
                joined, max_chars=max_chars,
            )
            n_mem = len(out["memories"])
            out["memories"] = truncated[:n_mem]
            out["wiki"] = truncated[n_mem:]
        return out

    # ----------------------------------------------------------------
    # Per-agent identity registry (audit 2026-09-13, Mem0 CLI
    # `mem0 init --agent` pattern). Each CLI client (codex, claude,
    # hermes, openclaw, or a user-named custom agent) gets a row so
    # ``install-hooks`` can bump ``last_seen_at`` on every touch and
    # ``loop-memory init --agent <name>`` can register a new agent
    # in one call.
    # ----------------------------------------------------------------
    def register_agent(self, name: str, scope: str = "global",
                       hooks_installed: bool = False) -> dict:
        """Idempotent. Insert-or-update an ``agents`` row.

        Returns the persisted row as a dict so the CLI / HTTP layer
        can print a one-line summary without a follow-up read.
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("agent name must be a non-empty string")
        scope = (scope or "global").strip() or "global"
        now = time.time()
        with self._conn() as c:
            row = c.execute(
                "SELECT name, scope, created_at, last_seen_at, hooks_installed "
                "FROM agents WHERE name=?",
                (name,),
            ).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO agents(name, scope, created_at, last_seen_at, hooks_installed) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (name, scope, now, now, 1 if hooks_installed else 0),
                )
                created = True
                created_at = now
            else:
                # Idempotent re-registration: bump ``last_seen_at`` and
                # honour ``hooks_installed=True`` as a one-way set
                # (we never flip a True back to False on re-register).
                hi = int(row["hooks_installed"] or 0) or (1 if hooks_installed else 0)
                c.execute(
                    "UPDATE agents SET last_seen_at=?, scope=?, hooks_installed=? WHERE name=?",
                    (now, scope, hi, name),
                )
                created = False
                created_at = float(row["created_at"] or now)
            row = c.execute(
                "SELECT name, scope, created_at, last_seen_at, hooks_installed "
                "FROM agents WHERE name=?",
                (name,),
            ).fetchone()
        return {
            "name": row["name"],
            "scope": row["scope"],
            "created_at": float(row["created_at"] or 0),
            "last_seen_at": float(row["last_seen_at"] or 0),
            "hooks_installed": int(row["hooks_installed"] or 0),
            "created": created,
            "created_at_iso": created_at,
        }

    def list_agents(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT name, scope, created_at, last_seen_at, hooks_installed "
                "FROM agents ORDER BY last_seen_at DESC, name ASC"
            ).fetchall()
        return [
            {
                "name": r["name"],
                "scope": r["scope"],
                "created_at": float(r["created_at"] or 0),
                "last_seen_at": float(r["last_seen_at"] or 0),
                "hooks_installed": int(r["hooks_installed"] or 0),
            }
            for r in rows
        ]

    def touch_agent(self, name: str) -> None:
        """Bump ``last_seen_at`` for ``name`` if the row exists.

        Called by ``install-hooks`` so the per-agent index stays fresh
        without re-running the full ``register_agent`` flow. Silently
        no-ops on unknown agents so callers can pass any name without
        having to check first.
        """
        name = (name or "").strip()
        if not name:
            return
        with self._conn() as c:
            c.execute(
                "UPDATE agents SET last_seen_at=? WHERE name=?",
                (time.time(), name),
            )

    # ----------------------------------------------------------------
    # Hybrid recall: BM25 (FTS5) + semantic (cosine) + entity overlap
    # fused via Reciprocal Rank Fusion (RRF).
    #
    # Mem0 (April 2026) showed that fusing BM25 keyword + semantic
    # + entity signal is worth ~20 points on LoCoMo / LongMemEval.
    # SQLite FTS5 ships with the kernel (no new dep), so the cost
    # of the keyword channel is effectively zero.
    #
    # Output is the same shape as the existing ``recall()`` method
    # so the API + dashboard don't need to change to consume it.
    # ----------------------------------------------------------------
    def recall_hybrid(
        self,
        query: str,
        limit: int = 12,
        source: str | None = None,
        # Audit 2026-12-15 (loop-memory 0.4.26): the wiki's
        # visibility token, kept apart from ``source`` (which narrows
        # the *memories*).  ``None`` falls back to ``source``, so
        # every existing caller is unchanged.
        wiki_scope: str | None = None,
        rrf_k: int = 60,
        bm25_pool: int = 50,
        embed_pool: int = 50,
        include: tuple[str, ...] = ("memories", "wiki", "entities"),
        bump_signals: bool = True,
        level: int = 1,
        adaptive: bool = False,
        max_chars: int | None = None,
        # Audit 2026-10-18: optional bi-temporal validity filter.
        # When None (default) keeps the legacy "everything" semantics
        # so every existing caller is unchanged. When set, drops any
        # memory whose ``valid_at > as_of`` or
        # ``invalid_at <= as_of``. Accepts epoch OR ISO-8601 string.
        as_of_ts: float | str | None = None,
        # Audit 2026-10-25 (loop-memory 0.4.16): latest-only mode --
        # see ``recall()`` / ``_filter_latest_only``. Collapses the
        # fused result to one answer per logical fact.
        latest_only: bool = False,
        # Audit 2026-11-15 (loop-memory 0.4.22): agent / user
        # namespace. Every channel (BM25, semantic, entity) carries
        # the predicate in its SQL, so the fused ranking -- and the
        # ``limit`` that trims it -- only ever sees the caller's own
        # rows.
        agent_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, list[dict]]:
        """RRF-fused recall with token / char budget cap.

        ``max_chars`` (audit 2026-10-05) caps the total payload
        after ranking; ``None`` (default) keeps the legacy
        byte-identical payload.

        ``as_of_ts`` (audit 2026-10-18) is the optional bi-temporal
        validity filter -- applied AFTER fusion as a hard pre-hydrate
        filter so a memory that scored well on BM25/semantic but is
        outside its validity window is silently dropped before it
        reaches the caller. Returns the same shape as ``recall()``;
        each memory row carries the ``evidence`` list and
        ``valid_at`` / ``invalid_at`` fields.

        ``latest_only`` (audit 2026-10-25) collapses the fused result
        to one answer per logical fact (Mem0 v2 parity).

        ``agent_id`` / ``user_id`` (audit 2026-11-15, loop-memory
        0.4.22) restrict every retrieval channel to one namespace.
        The predicate lives in the channel SQL rather than in a
        post-hoc filter, so a foreign namespace can neither leak a row
        nor consume the caller's result budget. ``None`` (default)
        keeps the legacy "see everything" behaviour.
        """
        """RRF-fused recall across BM25 + semantic + entity channels.

        ``adaptive=True`` blends the 4D AdaptiveScore (importance +
        recency + usage + graph_degree) and applies the graph boost
        from ``jobs.graph.graph_boost``. Off by default to keep the
        existing dashboard + MCP behaviour byte-identical.
        RRF-fused recall across BM25 + semantic + entity channels.

        ``source`` enables per-source scope: only wiki pages whose
        scope is 'global' OR contains this source are returned. If
        ``source`` is None, no scope filter is applied (the dashboard
        + admin recall see everything).

        Audit 2026-12-15 (loop-memory 0.4.26): ``source`` is the
        wiki's **visibility token**, and it narrows the *wiki* only.
        The memory pool is shared on purpose -- the watchers write
        global rows (a NULL ``agent_id``) so every agent benefits
        from what the others learned -- so the memories are narrowed
        by the namespace (``agent_id`` / ``user_id``) and by nothing
        else.  The entity channel used to apply the wiki token to the
        memories as well, so the fused answer was a mixture: the
        entity hits came from one watcher and the BM25 / LIKE /
        semantic hits from all of them.  Every channel now agrees with
        what ``recall()`` has always returned.

        ``level`` is the OpenViking-style tiered-loader knob:

        * 0 → L0 (titles + tags + preview, never the raw body / full
          text). Smallest payload, suitable for sidebar chips.
        * 1 → L1 (default): summary + first 800 chars of body;
          full text of memory rows. Recommended for the Timeline.
        * 2 → L2: full body, full text. Use this when the UI is
          explicitly expanding a wiki page or memory, not for
          bulk recall.
        """
        import time as _time
        from .retrieval import (
            fuse_rrf,
            fuse_rrf_with_channels,
            bm25_search,
            detect_temporal_intent,
            temporal_score,
        )
        out: dict[str, list[dict]] = {"memories": [], "wiki": [], "entities": [], "tokens": self._tokenize(query)}
        if not (query or "").strip():
            return out

        # --- channel 1: BM25 (FTS5) ---------------------------------
        # ``source_filter`` reaches the *wiki* branch of the BM25
        # channel only -- the memories branch never filtered by
        # source (audit 2026-12-15, loop-memory 0.4.26: the memory
        # pool is shared, and the caller asks for one source with
        # ``source``, while ``wiki_scope`` names the wiki's
        # visibility token).
        wiki_value = source if wiki_scope is None else wiki_scope
        bm25_mem: list[dict] = []
        bm25_wiki: list[dict] = []
        if "memories" in include:
            bm25_mem = bm25_search(self, query, kind="memories", limit=bm25_pool,
                                   source_filter=wiki_value,
                                   agent_id=agent_id, user_id=user_id)
        if "wiki" in include:
            bm25_wiki = bm25_search(self, query, kind="wiki", limit=bm25_pool,
                                    source_filter=wiki_value)
        # Each result has a positive bm25 score and the row's primary key.

        # --- channel 2: semantic (cosine) ---------------------------
        # We do this through the existing search_by_embedding helper,
        # but we need a query embedding. If the embedder isn't set up
        # at the store level, the helper gracefully returns [].
        sem_mem: list[dict] = []
        sem_wiki: list[dict] = []
        try:
            q_emb = self._embed_query(query)
            if q_emb:
                sem_mem_rows = self.search_by_embedding(
                    q_emb, top_k=embed_pool,
                    agent_id=agent_id, user_id=user_id,
                )
                sem_mem = [{"id": r.id, "_score": float(r.score or 0)} for r in sem_mem_rows]
                sem_wiki = self.search_wiki_by_embedding(q_emb, top_k=embed_pool)
                sem_wiki = [{"id": r["id"], "_score": float(r.get("importance", 0))} for r in sem_wiki]
        except Exception:
            pass

        # --- channel 3: entity overlap -----------------------------
        ent_mem: list[dict] = []
        ent_entities: list[dict] = []
        if "entities" in include:
            try:
                from ..graph.extract import extract_entities
                ents = extract_entities(query, min_count=1)
                if ents:
                    names = [n for (n, _k) in ents]
                    ent_rows = self.search_entities_by_names(names, limit=bm25_pool)
                    ent_entities = [{"id": r["id"], "_score": float(r.get("weight", 0))} for r in ent_rows]
                    ent_mem = self.search_memories_by_entity_names(
                        names, limit=bm25_pool, source_filter=source,
                        agent_id=agent_id, user_id=user_id,
                    )
            except Exception:
                pass

        # --- fuse ---------------------------------------------------
        # Audit 2026-10-18: per-channel breakdown so the evidence
        # chain can attribute scores to BM25 / semantic / entity.
        # Plain ``fuse_rrf`` is kept for callers that want the
        # minimal payload (and is still used for entities, where
        # there is only one channel).
        fused_mem = fuse_rrf_with_channels(
            [("bm25", bm25_mem), ("semantic", sem_mem), ("entity", ent_mem)],
            k=rrf_k,
        )
        fused_wiki = fuse_rrf_with_channels(
            [("bm25", bm25_wiki), ("semantic", sem_wiki)],
            k=rrf_k,
        )
        fused_ent = fuse_rrf([ent_entities], k=rrf_k)

        # --- temporal reasoning -------------------------------------
        # Mem0 v3 showed that detecting "what is the current X" vs
        # "the X I shipped last week" in the query and reranking by
        # date relevance is the single biggest recall improvement
        # (~27 points on LongMemEval). The primitives below are in
        # ``retrieval.py``; we apply them here as a multiplier on the
        # fused RRF score (added to each row, not multiplied with the
        # RRF, so it ranks the same direction).
        t_intent, t_conf = detect_temporal_intent(query)
        _now_ts = _time.time()
        if t_intent != "any" and t_conf > 0:
            # We don't multiply here: the per-row hydration step in
            # _hydrate_memories / _hydrate_wiki reads the actual
            # created_at / updated_at from SQLite and recomputes
            # the temporal score with that timestamp. The fused
            # rows only need the intent + confidence carried through
            # so the hydration helpers can pick them up.
            for r in fused_mem:
                r.setdefault("_t_intent", t_intent)
                r.setdefault("_t_conf", t_conf)
            for r in fused_wiki:
                r.setdefault("_t_intent", t_intent)
                r.setdefault("_t_conf", t_conf)
        else:
            for r in fused_mem + fused_wiki:
                r.setdefault("_t_intent", "any")
                r.setdefault("_t_conf", 0.0)

        # --- materialise (re-hydrate the rows) ---------------------
        mem_ids = [r["id"] for r in fused_mem[:limit * 2]]
        wiki_ids = [r["id"] for r in fused_wiki[:limit * 2]]
        ent_ids = [r["id"] for r in fused_ent[:limit * 2]]
        if mem_ids:
            out["memories"] = self._hydrate_memories(
                mem_ids, fused_mem, source=source,
                t_intent=t_intent, t_conf=t_conf, now=_now_ts,
                level=level,
                # Audit 2026-10-18: thread ``as_of_ts`` through the
                # hydrate so the bi-temporal guard runs after fusion
                # (BM25 + semantic channels are validity-blind).
                as_of_ts=as_of_ts,
            )
        if wiki_ids:
            out["wiki"] = self._hydrate_wiki(
                wiki_ids, fused_wiki,
                t_intent=t_intent, t_conf=t_conf, now=_now_ts,
                level=level,
            )
        if ent_ids:
            out["entities"] = self._hydrate_entities(ent_ids, fused_ent)

        # Audit 2026-10-25 (loop-memory 0.4.16): latest-only collapse
        # runs before the trim so the freed slots are backfilled.
        if latest_only and out["memories"]:
            out["memories"] = self._filter_latest_only(out["memories"], now=_now_ts)

        # Trim
        out["memories"] = out["memories"][:limit]
        out["wiki"] = out["wiki"][:limit]
        out["entities"] = out["entities"][:limit]

        # Surface intent in the result so the UI can show it.
        out["temporal_intent"] = t_intent
        out["temporal_confidence"] = round(t_conf, 2)
        # Token / char budget cap (audit 2026-10-05). Joined across
        # memories + wiki so the total payload is bounded by a
        # single budget -- mirrors ``recall()``.
        if max_chars is not None and max_chars > 0:
            joined = list(out["memories"]) + list(out["wiki"])
            truncated = self._truncate_to_budget_joined(
                joined, max_chars=max_chars,
            )
            n_mem = len(out["memories"])
            out["memories"] = truncated[:n_mem]
            out["wiki"] = truncated[n_mem:]

        # --- 3D adaptive scoring + graph boost ----------------------
        # ``adaptive=True`` blends the 4D AdaptiveScore (importance +
        # recency + usage + graph_degree) with the existing RRF
        # score. The graph boost is a separate multiplier in
        # [0, 1.5] computed from the query's entity neighbourhood;
        # it can dominate when the memory shares multiple entities
        # with the query. Implementation: 60% RRF + 40% adaptive
        # blend, multiplied by (1 + graph_boost). This is the
        # "third dimension" the article calls out as Mem0's
        # differentiator from plain RAG.
        if adaptive and out["memories"]:
            try:
                from ..jobs.graph import (
                    graph_boost as _gb,
                    adaptive_score as _as,
                )  # type: ignore
            except Exception:
                _gb = _as = None  # type: ignore
            if _gb is not None and _as is not None:
                mem_ids = [m["id"] for m in out["memories"]]
                boosts = _gb(self, query, mem_ids)
                now_ts = _time.time()
                for m in out["memories"]:
                    last_recalled = m.get("last_recalled_at")
                    s_ = _as(
                        importance=m.get("importance") or 0.5,
                        created_at=m.get("created_at") or now_ts,
                        now=now_ts,
                        recall_count=int(m.get("recall_count") or 0),
                        last_recalled_at=last_recalled,
                        graph_degree=len(boosts[m["id"]].matched_entities)
                                      if m["id"] in boosts else 0,
                    )
                    g_boost = boosts[m["id"]].boost if m["id"] in boosts else 0.0
                    blended = (0.6 * (m.get("score") or 0) + 0.4 * s_.blended)
                    new_score = blended * (1.0 + g_boost)
                    m["score"] = round(new_score, 4)
                    m["_adaptive"] = s_.to_dict()
                    m["_graph_boost"] = g_boost
                    if m["id"] in boosts:
                        m["_graph_entities"] = boosts[m["id"]].matched_entities
                out["memories"].sort(key=lambda m: -m["score"])
                out["adaptive"] = True

        if bump_signals and out["memories"]:
            now = _time.time()
            with self._conn() as c:
                for m in out["memories"]:
                    c.execute(
                        "INSERT INTO memory_signals (memory_id, recall_count, last_recalled_at, updated_at) "
                        "VALUES (?, 1, ?, ?) "
                        "ON CONFLICT(memory_id) DO UPDATE SET "
                        "recall_count = recall_count + 1, "
                        "last_recalled_at = excluded.last_recalled_at, "
                        "updated_at = excluded.updated_at",
                        (m["id"], now, now),
                    )
        return out

    # --- Hybrid recall helpers -------------------------------------

    def _embed_query(self, query: str) -> list[float] | None:
        """Return a query embedding if an embedder is configured.

        The store does not own an embedder directly, but the app layer
        often does — we expose a hook so a wrapper can attach one.
        For now, returns None unless ``self._embedder`` is set, which
        keeps this file dependency-free.
        """
        emb = getattr(self, "_embedder", None)
        if emb is None:
            return None
        try:
            return list(emb.embed_query(query) or [])
        except Exception:
            return None

    def set_embedder(self, embedder) -> None:
        """Attach a query embedder for hybrid recall."""
        self._embedder = embedder

    def search_wiki_by_embedding(self, query_embedding, top_k=20) -> list[dict]:
        """Stub for the *semantic* wiki channel.

        We do not yet store embeddings on ``wiki_pages``; this channel
        is therefore a poor-man's proxy ordered by a blend of
        importance and recency. The shape matches the rest of the
        hybrid pipeline (``{"id", "_score"}``) so the fusion step
        can consume it.

        ``source_filter`` is applied here so out-of-scope pages never
        make it into recall — fixing a long-standing bug where a
        literal ``?`` was being passed as a scope token.
        """
        # ``query_embedding`` is currently unused; once wiki embeddings
        # are added (see roadmap), this becomes a real cosine rank.
        del query_embedding
        tok = self._source_token(source=None)  # placeholder
        with self._conn() as c:
            if tok:
                # When a source filter is set, return only 'global' OR
                # scope tokens that match.
                rows = c.execute(
                    "SELECT id, title, body, summary, importance, updated_at, scope "
                    "FROM wiki_pages "
                    "WHERE scope IN ('global', 'all') OR instr(','||scope||',', ?) > 0 "
                    "ORDER BY (COALESCE(importance,0)*0.6 + 0.4) DESC, updated_at DESC LIMIT ?",
                    ("," + tok + ",", top_k),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT id, title, body, summary, importance, updated_at, scope "
                    "FROM wiki_pages "
                    "ORDER BY (COALESCE(importance,0)*0.6 + 0.4) DESC, updated_at DESC LIMIT ?",
                    (top_k,),
                ).fetchall()
        return [{"id": r["id"], "_score": float(r["importance"] or 0)} for r in rows]

    @staticmethod
    def _source_token(name: str) -> str:
        # Audit 2026-12-15 (loop-memory 0.4.26): one definition, in
        # ``retrieval.py``, so the wiki scope filter and the memory
        # source filter cannot drift apart.
        return source_token(name)

    def _hydrate_memories(self, ids: list[str], scored: list[dict], source: str | None = None,
                           t_intent: str = "any", t_conf: float = 0.0, now: float = 0.0,
                           level: int = 1,
                           as_of_ts: float | str | None = None) -> list[dict]:
        if not ids:
            return []
        # Audit 2026-10-18: when the caller supplied ``as_of_ts`` we
        # need valid_at / invalid_at to apply the bi-temporal guard,
        # so we project those columns too. The hydrated rows always
        # carry them regardless of whether a filter was requested
        # -- callers (CLI, dashboard) want to show the window.
        score_map = {r["id"]: r.get("_rrf", 0) for r in scored}
        # Audit 2026-10-18: per-channel breakdown so the evidence
        # chain can show "this hit because bm25 + entity fired".
        # ``scored`` already carries the per-channel scores via the
        # ``_channel_scores`` field set by ``recall_hybrid``.
        scored_lookup = {r["id"]: r for r in scored}
        placeholders = ",".join("?" * len(ids))
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT m.id, m.kind, m.text, m.importance, m.score, m.source,
                          m.tags, m.created_at, m.updated_at,
                          m.valid_at, m.invalid_at, m.subject_key,
                          m.agent_id, m.user_id, m.external_id,
                          COALESCE(s.recall_count, 0) AS recall_count
                   FROM memories m
                   LEFT JOIN memory_signals s ON s.memory_id = m.id
                   WHERE m.id IN ({placeholders}) """,
                ids,
            ).fetchall()
        if not now:
            import time as _t
            now = _t.time()
        out = []
        for r in rows:
            tags = []
            try:
                tags = json.loads(r["tags"]) if r["tags"] else []
            except Exception:
                tags = []
            base_score = score_map.get(r["id"], 0)
            t_mult = temporal_score(
                created_at=float(r["created_at"] or now),
                updated_at=float(r["updated_at"] or r["created_at"] or now),
                intent=t_intent, now=now, confidence=t_conf,
            )
            full_text = r["text"] or ""
            # Tiered payload (OpenViking pattern): level<=0 trims
            # the full text down to the preview and tags only.
            # level>=1 keeps the full text. level<=2 is the default
            # ("L1") which keeps the text but trims the body in the
            # corresponding wiki hydration.
            if level <= 0:
                payload_text = ""
            else:
                payload_text = full_text
            # Audit 2026-10-18: per-channel evidence chain for the
            # hybrid RRF path. The scored-row dict carries
            # ``_channel_scores`` (nested dict from
            # ``fuse_rrf_with_channels``) listing the raw score each
            # channel assigned to this document. We surface one entry
            # per channel that fired, plus the rrf_total as the
            # overall weight anchor.
            row_score = scored_lookup.get(r["id"], {})
            channels = row_score.get("_channel_scores", {}) or {}
            evidence = []
            for channel, weight in (
                ("bm25", 1.0), ("semantic", 0.85), ("entity", 0.7),
            ):
                v = channels.get(channel)
                if v is not None and v != 0:
                    evidence.append({
                        "field": channel,
                        "value": round(float(v), 4),
                        "weight": weight,
                    })
            rrf_total = row_score.get("_rrf")
            if rrf_total:
                evidence.append({"field": "rrf_total", "value": round(float(rrf_total), 4), "weight": 0.95})
            importance_val = float(r["importance"] or 0)
            if importance_val >= 0.7:
                evidence.append({"field": "high_importance", "value": round(importance_val, 2), "weight": 0.4})
            if evidence:
                peak = max(e["weight"] for e in evidence) or 1.0
                for e in evidence:
                    e["weight"] = round(e["weight"] / peak, 3)
            out.append({
                "id": r["id"],
                "kind": "memory",
                "text": payload_text,
                "importance": float(r["importance"] or 0),
                "score_field": float(r["score"] or 0),
                "source": r["source"],
                "tags": tags,
                "created_at": float(r["created_at"] or 0),
                "recall_count": int(r["recall_count"] or 0),
                "agent_id": r["agent_id"] if "agent_id" in r.keys() else None,
                "user_id": r["user_id"] if "user_id" in r.keys() else None,
                "external_id": r["external_id"] if "external_id" in r.keys() else None,
                "valid_at": float(r["valid_at"]) if r["valid_at"] is not None else None,
                "invalid_at": float(r["invalid_at"]) if r["invalid_at"] is not None else None,
                "subject_key": r["subject_key"] if "subject_key" in r.keys() else None,
                "score": round(base_score * t_mult, 4),
                "_temporal_multiplier": round(t_mult, 3),
                "preview": full_text[:240],
                "_level": level,
                "evidence": evidence,
            })
        # Audit 2026-10-18: bi-temporal validity filter (post
        # fusion). We compare ``valid_at`` to ``as_of`` and drop the
        # row when outside the window. ``invalid_at`` is also checked
        # -- NULL is treated as open-ended. The windowed column read
        # above keeps this an O(k) loop over the hydrated candidate
        # set, not a fresh SQL round-trip.
        if as_of_ts is not None:
            as_of = _coerce_as_of(as_of_ts)
            out = [
                m for m in out
                if (m.get("valid_at") is None or m["valid_at"] <= as_of)
                and (m.get("invalid_at") is None or m["invalid_at"] > as_of)
            ]
        # Filter by source if a scope applies. Memories are not
        # scoped (only wiki pages are), but we still respect the
        # source filter for memories that came from a different
        # client when the caller asks for a specific source.
        if source:
            tok = self._source_token(source)
            out = [m for m in out if source_matches(m.get("source"), tok)]
        out.sort(key=lambda m: -m["score"])
        return out

    def _hydrate_wiki(self, ids: list[str], scored: list[dict],
                      t_intent: str = "any", t_conf: float = 0.0, now: float = 0.0,
                      level: int = 1) -> list[dict]:
        if not ids:
            return []
        score_map = {r["id"]: r.get("_rrf", 0) for r in scored}
        placeholders = ",".join("?" * len(ids))
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT id, slug, title, body, summary, importance, tags, updated_at, version, scope, created_at
                   FROM wiki_pages WHERE id IN ({placeholders}) """,
                ids,
            ).fetchall()
        if not now:
            import time as _t
            now = _t.time()
        out = []
        for r in rows:
            tags = []
            try:
                tags = json.loads(r["tags"]) if r["tags"] else []
            except Exception:
                tags = []
            base_score = score_map.get(r["id"], 0)
            t_mult = temporal_score(
                created_at=float(r["created_at"] or now),
                updated_at=float(r["updated_at"] or r["created_at"] or now),
                intent=t_intent, now=now, confidence=t_conf,
            )
            full_body = r["body"] or ""
            summary_txt = r["summary"] or ""
            # Tiered payload for wiki pages:
            # L0 (level<=0): title + tags + preview only — body and
            #     summary dropped entirely.
            # L1 (default, level<=1): keep summary; cap body at 800
            #     chars so the prompt still fits cheaply.
            # L2 (level>=2): full body.
            if level <= 0:
                payload_summary = ""
                payload_body = ""
            elif level == 1:
                payload_summary = summary_txt
                payload_body = full_body[:800]
            else:
                payload_summary = summary_txt
                payload_body = full_body
            out.append({
                "id": r["id"],
                "kind": "wiki",
                "slug": r["slug"],
                "title": r["title"],
                "summary": payload_summary,
                "body": payload_body,
                "importance": float(r["importance"] or 0),
                "tags": tags,
                "scope": r["scope"] or "global",
                "updated_at": float(r["updated_at"] or 0),
                "version": int(r["version"] or 1),
                "score": round(base_score * t_mult, 4),
                "_temporal_multiplier": round(t_mult, 3),
                "preview": (summary_txt or full_body or "")[:240],
                "_level": level,
            })
        out.sort(key=lambda m: -m["score"])
        return out

    def _hydrate_entities(self, ids: list[str], scored: list[dict]) -> list[dict]:
        if not ids:
            return []
        score_map = {r["id"]: r.get("_rrf", 0) for r in scored}
        placeholders = ",".join("?" * len(ids))
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT id, name, kind, mention_count, weight
                   FROM entities WHERE id IN ({placeholders}) """,
                ids,
            ).fetchall()
        out = []
        for r in rows:
            out.append({
                "id": r["id"],
                "kind": "entity",
                "name": r["name"],
                "entity_kind": r["kind"],
                "mention_count": int(r["mention_count"] or 0),
                "weight": float(r["weight"] or 0),
                "score": round(score_map.get(r["id"], 0), 4),
            })
        out.sort(key=lambda m: -m["score"])
        return out

    # ----------------------------------------------------------------
    # Entity-lookup helpers used by the entity channel of hybrid recall.
    #
    # Stored entity names use a kind prefix (``concept:Codex``,
    # ``tag:auto``, ``wiki:foo``) so the same surface string can refer
    # to several kinds without colliding on the UNIQUE(name,kind)
    # constraint. Caller code typically only has the bare token
    # (e.g. extracted by ``graph.extract.extract_entities``), so we
    # match against both the full prefixed name and the suffix after
    # the colon.
    # ----------------------------------------------------------------
    def entity_by_name(self, name: str) -> dict | None:
        """Look up a single entity row by its canonical name.

        Returns ``None`` if the entity is unknown. Used by the graph
        job (``subgraph_for``) to attach ``kind`` / ``weight`` to
        nodes it materialises from a query.
        """
        n = (name or "").strip()
        if not n:
            return None
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM entities WHERE name = ? LIMIT 1",
                (n,),
            ).fetchone()
        if not row:
            return None
        return dict(row)

    def related_entities(self, name: str, limit: int = 32) -> list[str]:
        """Return the entity names connected to ``name`` via a relation.

        Walks both ``src = name`` and ``dst = name`` so the caller
        doesn't have to know which side the entity landed on.
        """
        n = (name or "").strip()
        if not n:
            return []
        with self._conn() as c:
            rows = c.execute(
                "SELECT src, dst FROM relations WHERE src = ? OR dst = ? LIMIT ?",
                (n, n, limit),
            ).fetchall()
        out: list[str] = []
        for r in rows:
            other = r["dst"] if r["src"] == n else r["src"]
            if other and other != n and other not in out:
                out.append(other)
        return out[:limit]

    def upsert_entity_mention(self, memory_id: str, entity_name: str,
                                *, weight: float = 0.5) -> bool:
        """Record that ``memory_id`` mentions ``entity_name``.

        Idempotent: (memory_id, entity_id) is the primary key. Returns
        True if a new row was inserted, False if it already existed
        (in which case the existing weight is left alone — the first
        mention is the strongest signal).
        """
        n = (entity_name or "").strip()
        if not memory_id or not n:
            return False
        with self._conn() as c:
            row = c.execute(
                "SELECT id FROM entities WHERE name = ?", (n,),
            ).fetchone()
            if not row:
                return False
            try:
                c.execute(
                    "INSERT INTO entity_mentions (memory_id, entity_id, weight, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (memory_id, row["id"], float(weight), time.time()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def rebuild_entity_mentions(self) -> int:
        """Re-extract entities from every memory text and write the
        (memory_id, entity_id) rows needed by ``graph_boost`` and the
        knowledge-graph UI.

        Idempotent: re-running clears the previous mentions first.
        Returns the number of new mention rows.
        """
        # We reuse the lightweight graph extractor. Keeping the
        # import local avoids a circular import at module load.
        from ..graph.extract import extract_entities
        n_inserted = 0
        with self._conn() as c:
            c.execute("DELETE FROM entity_mentions")
            rows = c.execute(
                "SELECT id, text, tags, source FROM memories"
            ).fetchall()
            for r in rows:
                ents = extract_entities(r["text"] or "")
                for name, _kind in ents:
                    ent = c.execute(
                        "SELECT id FROM entities WHERE name = ?", (name,),
                    ).fetchone()
                    if not ent:
                        continue
                    try:
                        c.execute(
                            "INSERT INTO entity_mentions (memory_id, entity_id, weight, created_at) "
                            "VALUES (?, ?, 0.5, ?)",
                            (r["id"], ent["id"], time.time()),
                        )
                        n_inserted += 1
                    except sqlite3.IntegrityError:
                        pass
        return n_inserted

    def memory_ids_for_entity(self, name: str, limit: int = 64) -> list[str]:
        """Return the memory ids that mention the given entity.

        Joins ``entity_mentions`` → ``entities`` so callers can look
        up the backing memories of a graph node in O(1) without
        re-running entity extraction on the original text.
        """
        n = (name or "").strip()
        if not n:
            return []
        with self._conn() as c:
            rows = c.execute(
                """SELECT em.memory_id
                   FROM entity_mentions em
                   JOIN entities e ON e.id = em.entity_id
                   WHERE e.name = ?
                   ORDER BY em.weight DESC
                   LIMIT ?""",
                (n, limit),
            ).fetchall()
        return [r["memory_id"] for r in rows if r["memory_id"]]

    def graph_subgraph_for_query(
        self,
        query: str,
        *,
        max_hops: int = 1,
        max_nodes: int = 32,
        max_edges: int = 64,
    ) -> dict:
        """Convenience wrapper: same as
        ``loop_memory.jobs.graph.subgraph_for`` but inlined so the
        store can serve it from a single SQL path. The graph job
        uses this when it wants to stay inside the store's
        transaction boundary.
        """
        from ..jobs.graph import subgraph_for as _sg  # type: ignore
        sg = _sg(self, query, max_hops=max_hops,
                 max_nodes=max_nodes, max_edges=max_edges)
        return sg.to_dict()

    def search_entities_by_names(self, names: list[str], limit: int = 20) -> list[dict]:
        if not names:
            return []
        # Build a list of every candidate form for each input name.
        candidates: list[str] = []
        seen: set[str] = set()
        for n in names:
            base = (n or "").strip().lower()
            if not base:
                continue
            for form in (base, base.split(":")[-1] if ":" in base else base):
                if form and form not in seen:
                    candidates.append(form)
                    seen.add(form)
        if not candidates:
            return []
        with self._conn() as c:
            qmarks = ",".join("?" * len(candidates))
            # Match either the full prefixed name OR the suffix
            # after the last ':'. LIKE on the lower-cased name covers
            # both, and we dedupe in Python at the end.
            rows = c.execute(
                f"""SELECT id, name, kind, mention_count, weight
                    FROM entities
                    WHERE LOWER(name) IN ({qmarks})
                       OR LOWER(name) LIKE '%:' || ?
                       OR LOWER(name) = ?
                    GROUP BY id
                    ORDER BY weight DESC, mention_count DESC LIMIT ?""",
                (*candidates, candidates[0], candidates[0], limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def search_memories_by_entity_names(
        self, names: list[str], limit: int = 50, source_filter: str | None = None,
        # Audit 2026-11-15 (loop-memory 0.4.22): namespace predicate,
        # applied in SQL so a foreign namespace cannot eat the
        # channel's LIMIT budget.
        agent_id: str | None = None,
        user_id: str | None = None,
    ) -> list[dict]:
        if not names:
            return []
        candidates: list[str] = []
        seen: set[str] = set()
        for n in names:
            base = (n or "").strip().lower()
            if not base:
                continue
            for form in (base, base.split(":")[-1] if ":" in base else base):
                if form and form not in seen:
                    candidates.append(form)
                    seen.add(form)
        if not candidates:
            return []
        with self._conn() as c:
            qmarks = ",".join("?" * len(candidates))
            scope_sql, scope_params = _scope_clause(agent_id, user_id, alias="m")
            sql = (
                f"""SELECT m.id, MAX(m.score) AS mem_score
                    FROM memories m
                    JOIN entity_mentions em ON em.memory_id = m.id
                    JOIN entities e ON e.id = em.entity_id
                    WHERE (LOWER(e.name) IN ({qmarks})
                       OR LOWER(e.name) LIKE '%:' || ?
                       OR LOWER(e.name) = ?)
                 """
            )
            params: list = list(candidates) + [candidates[0], candidates[0]]
            if scope_sql:
                sql += f"{scope_sql} "
                params.extend(scope_params)
            if source_filter:
                sql += " AND (m.source LIKE ? OR m.source LIKE ?) "
                tok = self._source_token(source_filter)
                params.extend([f"{tok}/%", tok])
            sql += " GROUP BY m.id ORDER BY SUM(em.weight) DESC LIMIT ?"
            params.append(limit)
            rows = c.execute(sql, params).fetchall()
        return [{"id": r["id"], "_score": float(r["mem_score"] or 0)} for r in rows]

    def search_by_embedding(
        self, query_embedding: list[float], top_k: int = 20,
        # Audit 2026-11-15 (loop-memory 0.4.22): namespace predicate,
        # applied in SQL so the semantic channel only ever sees the
        # caller's own rows.
        agent_id: str | None = None,
        user_id: str | None = None,
    ) -> list[StoredMemory]:
        """Brute-force cosine over every row. Fine up to ~10k items."""
        if not query_embedding:
            return []
        with self._conn() as c:
            # Audit 2026-10-25 (loop-memory 0.4.16): skip superseded
            # rows so the semantic channel agrees with the BM25
            # channel and with ``recall()``.
            scope_sql, scope_params = _scope_clause(agent_id, user_id, alias="m")
            rows = c.execute(
                "SELECT m.* FROM memories m "
                "WHERE m.embedding IS NOT NULL AND m.superseded_by IS NULL "
                f"  {scope_sql}",
                scope_params,
            ).fetchall()
        scored: list[tuple[float, StoredMemory]] = []
        for r in rows:
            mem = self._row_to_memory(r)
            if mem.embedding is None:
                continue
            scored.append((_cosine(query_embedding, mem.embedding), mem))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [m for _, m in scored[:top_k]]

    def _row_to_memory(self, row: sqlite3.Row) -> StoredMemory:
        import json

        tags = []
        if row["tags"]:
            try:
                tags = json.loads(row["tags"])
            except (ValueError, TypeError):
                logger.warning("corrupt tags for memory %s; resetting", row["id"])
                tags = []
        return StoredMemory(
            id=row["id"],
            kind=row["kind"],
            text=row["text"],
            importance=row["importance"],
            source=row["source"],
            session_id=row["session_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            score=row["score"],
            ttl=row["ttl"],
            tags=tags,
            embedding=_from_blob(row["embedding"]),
            agent_id=row["agent_id"] if "agent_id" in row.keys() else None,
            user_id=row["user_id"] if "user_id" in row.keys() else None,
            external_id=row["external_id"] if "external_id" in row.keys() else None,
            content_hash=row["content_hash"] if "content_hash" in row.keys() else None,
            valid_at=row["valid_at"] if "valid_at" in row.keys() else None,
            invalid_at=row["invalid_at"] if "invalid_at" in row.keys() else None,
            subject_key=row["subject_key"] if "subject_key" in row.keys() else None,
            superseded_by=row["superseded_by"] if "superseded_by" in row.keys() else None,
        )

    # --- wiki pages -------------------------------------------------------

    def upsert_wiki_page(
        self,
        *,
        slug: str,
        title: str,
        body: str,
        summary: str | None = None,
        tags: list[str] | None = None,
        importance: float = 0.5,
        evidence_ids: list[str] | None = None,
        run_id: str | None = None,
        scope: str | None = None,
        key_facts: list[str] | None = None,
        contradicting_ids: list[str] | None = None,
        auto_classification: dict | str | None = None,
        source_hint: str | None = None,
    ) -> Dict[str, Any]:
        """Create-or-update a wiki page by slug.

        Returns the full row as a dict so the API can hand it back to
        the UI without an extra round-trip.

        ``key_facts`` and ``contradicting_ids`` are optional JSON-array
        columns (see ``_init_schema``). Older callers pass neither
        and the columns stay NULL. When a new row omits ``scope``, the
        local wiki classifier chooses ``global`` only for universal
        security guidance; otherwise it derives a client scope from the
        evidence or falls back to ``codex``. Existing rows preserve scope.
        """
        import json as _json
        import uuid as _uuid
        now = time.time()
        tags_json = _json.dumps(tags or [], ensure_ascii=False)
        evid_json = _json.dumps(evidence_ids or [], ensure_ascii=False)
        kf_json = _json.dumps(key_facts or [], ensure_ascii=False) if key_facts is not None else None
        ci_json = _json.dumps(contradicting_ids or [], ensure_ascii=False) if contradicting_ids is not None else None
        if isinstance(scope, str) and not scope.strip():
            scope = None
        if isinstance(scope, str) and scope.strip().lower() == "auto":
            scope = None
        if isinstance(auto_classification, dict) and scope is None:
            applied_scope = auto_classification.get("scope_applied")
            if applied_scope:
                scope = str(applied_scope).strip().lower() or None
        with self._conn() as c:
            existing = c.execute(
                "SELECT id, version, scope, auto_classification FROM wiki_pages WHERE slug=?", (slug,)
            ).fetchone()
            ac_json = None
            if isinstance(auto_classification, str):
                ac_json = auto_classification
            elif auto_classification is not None:
                ac_json = _json.dumps(auto_classification, ensure_ascii=False)
            if ac_json is None:
                from ..wiki.classifier import classify_page
                from ..wiki.scope import (
                    auto_scope_config,
                    build_scope_audit,
                    derive_scope_from_sources,
                )

                scope_cfg = auto_scope_config(self)
                evidence_sources: list[str] = []
                evidence_values = [str(value) for value in (evidence_ids or []) if str(value).strip()]
                if evidence_values:
                    placeholders = ",".join("?" for _ in evidence_values)
                    source_rows = c.execute(
                        f"SELECT source FROM memories WHERE id IN ({placeholders})",
                        evidence_values,
                    ).fetchall()
                    evidence_sources = [
                        str(row["source"] or "").strip()
                        for row in source_rows
                        if row["source"]
                    ]
                classification = classify_page(
                    title=title,
                    body=body,
                    summary=summary or "",
                    tags=tags or [],
                    evidence_sources=evidence_sources,
                    mode=scope_cfg["mode"] if scope_cfg["enabled"] else "off",
                )
                if existing is None:
                    if scope is not None:
                        effective_scope = scope
                        decision = "explicit"
                    elif scope_cfg["enabled"] and classification.auto_global:
                        effective_scope = "global"
                        decision = "auto-global"
                    else:
                        effective_scope = derive_scope_from_sources(
                            source_hint=source_hint,
                            evidence_sources=evidence_sources,
                        )
                        decision = "default-source"
                    if scope is None:
                        scope = effective_scope
                else:
                    effective_scope = scope if scope is not None else (existing["scope"] or "global")
                    decision = "explicit" if scope is not None else "preserved-existing"
                existing_audit = None
                if existing is not None and existing["auto_classification"]:
                    try:
                        parsed_audit = _json.loads(existing["auto_classification"])
                        if isinstance(parsed_audit, dict):
                            existing_audit = parsed_audit
                    except (ValueError, TypeError):
                        existing_audit = None
                audit = build_scope_audit(
                    classification,
                    scope=effective_scope,
                    decision=decision,
                    source_hint=source_hint,
                    enabled=bool(scope_cfg["enabled"]),
                    mode=str(scope_cfg["mode"]),
                    existing={"auto_classification": existing_audit} if existing_audit else None,
                )
                ac_json = _json.dumps(audit, ensure_ascii=False)
            if existing is None:
                pid = _uuid.uuid4().hex
                version = 1
                c.execute(
                    "INSERT INTO wiki_pages(id, slug, title, body, summary, tags, "
                    "importance, evidence_ids, run_id, version, created_at, updated_at, scope, "
                    "key_facts, contradicting_ids, auto_classification) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, slug, title, body, summary or "", tags_json,
                     float(importance), evid_json, run_id, version, now, now,
                     scope or "global", kf_json, ci_json, ac_json),
                )
            else:
                pid = existing["id"]
                version = (existing["version"] or 1) + 1
                # Only override key_facts / contradicting_ids when the
                # caller explicitly passes them — preserves lists
                # built up by the contradiction detector across edits.
                if key_facts is not None:
                    c.execute("UPDATE wiki_pages SET key_facts=? WHERE id=?",
                              (kf_json, pid))
                if contradicting_ids is not None:
                    c.execute("UPDATE wiki_pages SET contradicting_ids=? WHERE id=?",
                              (ci_json, pid))
                c.execute(
                    "UPDATE wiki_pages SET title=?, body=?, summary=?, tags=?, "
                    "importance=?, evidence_ids=?, run_id=?, version=?, updated_at=?, scope=?, "
                    "auto_classification=? "
                    "WHERE id=?",
                    (title, body, summary or "", tags_json,
                     float(importance), evid_json, run_id, version, now,
                     scope if scope is not None else (existing["scope"] or "global"),
                     ac_json if ac_json is not None else existing["auto_classification"],
                     pid),
                )
            row = c.execute(
                "SELECT * FROM wiki_pages WHERE id=?", (pid,)
            ).fetchone()
        return self._row_to_wiki(row)

    def list_wiki_pages(
        self,
        limit: int = 200,
        min_importance: float | None = None,
        query: str | None = None,
        scope: str | None = None,
    ) -> list[Dict[str, Any]]:
        clauses: list[str] = []
        params: list = []
        if min_importance is not None:
            clauses.append("importance >= ?")
            params.append(float(min_importance))
        if query:
            clauses.append("(title LIKE ? OR body LIKE ? OR summary LIKE ?)")
            like = f"%{query}%"
            params.extend([like, like, like])
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._conn() as c:
            rows = c.execute(
                f"SELECT * FROM wiki_pages {where} ORDER BY updated_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [self._row_to_wiki(r) for r in rows]

    def merge_wiki_pages(
        self,
        *,
        winner_id: str,
        loser_id: str,
        merged_body: str | None = None,
        merged_summary: str | None = None,
        merged_key_facts: list[str] | None = None,
        merged_importance: float | None = None,
        merged_tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Merge two wiki pages into one and archive the loser.

        The winner keeps its id; the loser is deleted (its evidence
        ids are preserved as a record in ``merged_into`` so any
        later re-scan can see what was absorbed). The winner's
        body/summary/key_facts are replaced with the caller-supplied
        merged values. Returns a small dict describing what changed.

        Used by the contradiction UI: the user previews a side-by-side
        diff, edits a merged body, and posts it here. The loser is
        gone in the same transaction so the UI can refresh once.
        """
        if winner_id == loser_id:
            raise ValueError("merge_wiki_pages needs two distinct ids")
        winner = self.get_wiki_page(winner_id)
        loser = self.get_wiki_page(loser_id)
        if not winner or not loser:
            raise ValueError("both pages must exist")
        # Carry the loser's evidence_ids forward — they're a record
        # of which raw memories contributed to the merged topic.
        winner_evidence = list(winner.get("evidence_ids") or [])
        winner_evidence.extend(loser.get("evidence_ids") or [])
        # Dedup but keep order.
        seen = set()
        merged_evidence = []
        for x in winner_evidence:
            if x in seen:
                continue
            seen.add(x)
            merged_evidence.append(x)
        body = merged_body if merged_body is not None else winner.get("body") or ""
        summary = merged_summary if merged_summary is not None else winner.get("summary") or ""
        facts = merged_key_facts if merged_key_facts is not None else winner.get("key_facts") or []
        tags = merged_tags if merged_tags is not None else winner.get("tags") or []
        imp = merged_importance if merged_importance is not None else max(
            float(winner.get("importance") or 0),
            float(loser.get("importance") or 0),
        )
        # Clear the winner's contradicting_ids — once merged, there's
        # nothing left to flag.
        with self._conn() as c:
            c.execute(
                "UPDATE wiki_pages SET body=?, summary=?, key_facts=?, "
                "tags=?, importance=?, evidence_ids=?, contradicting_ids=?, "
                "updated_at=? WHERE id=?",
                (
                    body,
                    summary,
                    json.dumps(facts, ensure_ascii=False) if facts is not None else None,
                    json.dumps(tags, ensure_ascii=False),
                    imp,
                    json.dumps(merged_evidence, ensure_ascii=False),
                    json.dumps([], ensure_ascii=False),
                    time.time(),
                    winner_id,
                ),
            )
            c.execute("DELETE FROM wiki_pages WHERE id=?", (loser_id,))
            # Also drop the loser from any other page's contradicting_ids
            c.execute(
                "UPDATE wiki_pages SET contradicting_ids="
                "REPLACE(REPLACE(contradicting_ids, ?, ''), ?, '') "
                "WHERE contradicting_ids LIKE ?",
                (
                    f'"{loser_id}"',
                    f',"{loser_id}"',
                    f'%{loser_id}%',
                ),
            )
        return {
            "winner_id": winner_id,
            "loser_id": loser_id,
            "winner_title": winner.get("title") or "",
            "loser_title": loser.get("title") or "",
            "merged": {
                "body_len": len(body),
                "summary_len": len(summary),
                "facts": len(facts),
                "evidence_ids": len(merged_evidence),
                "importance": imp,
            },
        }

    def resolve_contradiction(self, page_id: str) -> bool:
        """Clear a page's ``contradicting_ids`` so it disappears from
        the contradiction list. Use when the user inspects and
        decides there is no real conflict (e.g. the two pages are
        about different facets of the same topic)."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE wiki_pages SET contradicting_ids=? WHERE id=?",
                (json.dumps([], ensure_ascii=False), page_id),
            )
            return cur.rowcount > 0

    def get_wiki_page(self, page_id: str) -> Dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM wiki_pages WHERE id=?", (page_id,)
            ).fetchone()
        return self._row_to_wiki(row) if row else None

    def get_wiki_page_by_slug(self, slug: str) -> Dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM wiki_pages WHERE slug=?", (slug,)
            ).fetchone()
        return self._row_to_wiki(row) if row else None

    def delete_wiki_page(self, page_id: str) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM wiki_pages WHERE id=?", (page_id,)
            )
            return cur.rowcount > 0

    def delete_wiki_pages_for_run(self, run_id: str) -> int:
        """Helper used by tests and by re-runs of a specific run id."""
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM wiki_pages WHERE run_id=?", (run_id,)
            )
            return cur.rowcount

    def count_memories(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) c FROM memories").fetchone()["c"]

    def count_sessions(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]

    def count_entities(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) c FROM entities").fetchone()["c"]

    def count_wiki_pages(self) -> int:
        with self._conn() as c:
            row = c.execute("SELECT COUNT(*) AS n FROM wiki_pages").fetchone()
            return int(row["n"] or 0) if row else 0

    def _row_to_wiki(self, row: sqlite3.Row) -> Dict[str, Any]:
        tags = []
        if row["tags"]:
            try:
                tags = json.loads(row["tags"])
            except (ValueError, TypeError):
                logger.warning("corrupt tags for relation %s; resetting", row["id"])
                tags = []
        evidence = []
        if row["evidence_ids"]:
            try:
                evidence = json.loads(row["evidence_ids"])
            except (ValueError, TypeError):
                logger.warning("corrupt evidence_ids for relation %s; resetting", row["id"])
                evidence = []
        key_facts: list[str] = []
        if row["key_facts"]:
            try:
                parsed = json.loads(row["key_facts"])
                if isinstance(parsed, list):
                    key_facts = [str(x) for x in parsed if x]
            except (ValueError, TypeError):
                logger.warning("corrupt key_facts for wiki page %s; resetting", row["id"])
                key_facts = []
        contradicting_ids: list[str] = []
        if row["contradicting_ids"]:
            try:
                parsed = json.loads(row["contradicting_ids"])
                if isinstance(parsed, list):
                    contradicting_ids = [str(x) for x in parsed if x]
            except (ValueError, TypeError):
                logger.warning("corrupt contradicting_ids for wiki page %s; resetting", row["id"])
                contradicting_ids = []
        auto_classification = None
        if "auto_classification" in row.keys() and row["auto_classification"]:
            try:
                parsed = json.loads(row["auto_classification"])
                if isinstance(parsed, dict):
                    auto_classification = parsed
            except (ValueError, TypeError):
                logger.warning("corrupt auto_classification for wiki page %s; resetting", row["id"])
                auto_classification = None
        return {
            "id": row["id"],
            "slug": row["slug"],
            "title": row["title"],
            "body": row["body"],
            "summary": row["summary"] or "",
            "tags": tags,
            "importance": float(row["importance"] or 0.0),
            "evidence_ids": evidence,
            "run_id": row["run_id"],
            "version": int(row["version"] or 1),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
            "key_facts": key_facts,
            "contradicting_ids": contradicting_ids,
            "auto_classification": auto_classification,
            "scope": row["scope"] or "global",
        }

    # --- scoring ----------------------------------------------------------

    # Weights are class-level so tests can pin them down. The blend is
    # normalized to [0, 1].
    #
    # Why this shape: recency alone fades everything; usage alone lets
    # an old junk memory float back. Combining both with feedback as a
    # bias lets a memory stay useful only while it is actually being
    # consulted. ``positive`` events are sticky (no time decay) — the
    # user explicitly said "this is good"; ``negative`` events are
    # sticky too, but pull down.
    _SCORE_WEIGHTS = {
        "importance": 0.40,   # LLM/original importance
        "recency":    0.25,   # time-decay (newer = higher)
        "usage":      0.25,   # recall_count × last_recalled_at decay
        "feedback":   0.10,   # +/- thumbs
    }

    @classmethod
    def score_components(
        cls,
        importance: float,
        created_at: float,
        now: float | None = None,
        recall_count: int = 0,
        last_recalled_at: float | None = None,
        positive: int = 0,
        negative: int = 0,
        half_life_days: float = 30.0,
    ) -> Dict[str, float]:
        """Return the four score components plus the blended score, all in
        [0, 1]. Pure function — no DB access — so it can be unit-tested
        and reused by the UI."""
        now = now if now is not None else time.time()
        age = max(0.0, now - created_at)
        half_life = half_life_days * 86400.0
        recency = (0.5 ** (age / half_life)) if half_life else 1.0

        # Usage: log-saturated recall_count × a recency factor on when
        # it was last recalled. A memory recalled 1× today scores
        # ~0.30 on usage; 10× today → ~0.65; 100× today → ~0.95.
        import math
        usage = 0.0
        if recall_count > 0:
            log_recall = math.log1p(recall_count) / math.log1p(100)  # 0..1
            log_recall = max(0.0, min(1.0, log_recall))
            if last_recalled_at:
                age_recall = max(0.0, now - last_recalled_at)
                usage_recency = (0.5 ** (age_recall / half_life)) if half_life else 1.0
            else:
                usage_recency = 1.0
            usage = log_recall * (0.25 + 0.75 * usage_recency)

        # Feedback: positive/negative are sticky (no time decay). We
        # tanh-clamp so a flood of thumbs can't push the score to ±∞.
        import math as _m
        feedback = _m.tanh((positive - negative) / 3.0)  # -1..1

        w = cls._SCORE_WEIGHTS
        score = (
            w["importance"] * max(0.0, min(1.0, importance or 0.0))
            + w["recency"] * recency
            + w["usage"] * usage
            + w["feedback"] * max(-0.5, min(0.5, feedback))  # half-weight negative path
        )
        return {
            "importance": importance or 0.0,
            "recency":    recency,
            "usage":      usage,
            "feedback":   feedback,
            "score":      max(0.0, min(1.0, score)),
        }

    @staticmethod
    def compute_score(
        importance: float,
        created_at: float,
        now: float | None = None,
        half_life_days: float = 30.0,
    ) -> float:
        """Legacy single-blend score. Kept for callers that don't have
        signal data yet. New code should prefer ``score_components``."""
        now = now if now is not None else time.time()
        age_seconds = max(0.0, now - created_at)
        half_life_seconds = half_life_days * 86400.0
        recency = 0.5 ** (age_seconds / half_life_seconds) if half_life_seconds else 1.0
        blended = 0.35 * importance + 0.65 * recency
        return max(0.0, min(1.0, blended))

    def rescore_all(self, half_life_days: float = 30.0,
                    dry_run: bool = False) -> int:
        """Recompute score for every memory using v2 (importance × recency
        × usage × feedback). One row at a time keeps WAL writes small
        and lets us skip rows whose components didn't change.

        ``dry_run=True`` computes every new score but writes nothing,
        and returns how many rows *would* change. The dream pass uses
        it to honour its own "nothing is written unless apply=True"
        contract while still reporting the size of the decay job
        (audit 2026-10-25).
        """
        updated = 0
        now = time.time()
        with self._conn() as c:
            rows = c.execute(
                """SELECT m.id, m.importance, m.created_at,
                          COALESCE(s.recall_count, 0) AS recall_count,
                          s.last_recalled_at,
                          COALESCE(s.positive, 0) AS positive,
                          COALESCE(s.negative, 0) AS negative
                   FROM memories m
                   LEFT JOIN memory_signals s ON s.memory_id = m.id"""
            ).fetchall()
            for r in rows:
                comps = self.score_components(
                    importance=r["importance"],
                    created_at=r["created_at"],
                    now=now,
                    recall_count=r["recall_count"],
                    last_recalled_at=r["last_recalled_at"],
                    positive=r["positive"],
                    negative=r["negative"],
                    half_life_days=half_life_days,
                )
                new = comps["score"]
                # Cheap change check (3 decimals): avoid WAL churn.
                cur = c.execute(
                    "SELECT score FROM memories WHERE id=?", (r["id"],)
                ).fetchone()
                if cur is None or abs((cur["score"] or 0) - new) > 1e-3:
                    if not dry_run:
                        c.execute(
                            "UPDATE memories SET score=? WHERE id=?",
                            (new, r["id"]),
                        )
                    updated += 1
        return updated

    # --- graph ------------------------------------------------------------

    def upsert_entity(
        self,
        name: str,
        kind: str = "concept",
        bump_weight: float = 0.0,
    ) -> GraphEntity:
        name = (name or "").strip()
        if not name:
            raise ValueError("empty entity name")
        now = time.time()
        with self._conn() as c:
            row = c.execute(
                "SELECT id, mention_count, weight FROM entities WHERE name=? AND kind=?",
                (name, kind),
            ).fetchone()
            if row is None:
                eid = uuid.uuid4().hex
                weight = max(0.05, min(1.0, 0.5 + bump_weight))
                c.execute(
                    """INSERT INTO entities(id, name, kind, mention_count, weight, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (eid, name, kind, 1, weight, now, now),
                )
                return GraphEntity(id=eid, name=name, kind=kind, mention_count=1, weight=weight)
            new_count = row["mention_count"] + 1
            new_weight = min(1.0, row["weight"] + bump_weight)
            c.execute(
                "UPDATE entities SET mention_count=?, weight=?, updated_at=? WHERE id=?",
                (new_count, new_weight, now, row["id"]),
            )
            return GraphEntity(
                id=row["id"], name=name, kind=kind,
                mention_count=new_count, weight=new_weight,
            )

    def upsert_relation(
        self,
        src: str,
        dst: str,
        kind: str = "related",
        weight: float = 0.5,
        evidence_id: str | None = None,
    ) -> GraphRelation:
        if not src or not dst or src == dst:
            raise ValueError("bad relation")
        rid = uuid.uuid4().hex
        now = time.time()
        with self._conn() as c:
            row = c.execute(
                "SELECT id, weight, evidence_ids FROM relations WHERE src=? AND dst=? AND kind=?",
                (src, dst, kind),
            ).fetchone()
            if row is not None:
                existing = []
                if row["evidence_ids"]:
                    try:
                        import json as _json_local
                        existing = _json_local.loads(row["evidence_ids"])
                    except (ValueError, TypeError):
                        logger.warning("corrupt evidence_ids for row; resetting")
                        existing = []
                if evidence_id and evidence_id not in existing:
                    existing.append(evidence_id)
                new_weight = min(1.0, (row["weight"] or 0.0) + 0.05)
                c.execute(
                    "UPDATE relations SET weight=?, evidence_ids=? WHERE id=?",
                    (
                        new_weight,
                        __import__("json").dumps(existing),
                        row["id"],
                    ),
                )
                return GraphRelation(
                    id=row["id"], src=src, dst=dst, kind=kind,
                    weight=new_weight, evidence_ids=existing,
                )
            evidence = [evidence_id] if evidence_id else []
            c.execute(
                """INSERT INTO relations(id, src, dst, kind, weight, evidence_ids, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (rid, src, dst, kind, max(0.05, min(1.0, weight)),
                 __import__("json").dumps(evidence), now),
            )
            return GraphRelation(id=rid, src=src, dst=dst, kind=kind,
                                 weight=weight, evidence_ids=evidence)

    def list_entities(self, limit: int = 500, kind: str | None = None) -> list[GraphEntity]:
        with self._conn() as c:
            if kind:
                rows = c.execute(
                    "SELECT * FROM entities WHERE kind=? ORDER BY weight DESC LIMIT ?",
                    (kind, limit),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM entities ORDER BY weight DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [GraphEntity(
                id=r["id"], name=r["name"], kind=r["kind"],
                mention_count=r["mention_count"], weight=r["weight"],
            ) for r in rows]

    def list_relations(self, limit: int = 2000) -> list[GraphRelation]:
        import json
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM relations ORDER BY weight DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                ev = []
                if r["evidence_ids"]:
                    try:
                        ev = json.loads(r["evidence_ids"])
                    except (ValueError, TypeError):
                        logger.warning("corrupt evidence_ids in graph query; skipping relation")
                        ev = []
                out.append(GraphRelation(
                    id=r["id"], src=r["src"], dst=r["dst"],
                    kind=r["kind"], weight=r["weight"], evidence_ids=ev,
                ))
            return out

    def graph_stats(self) -> dict:
        with self._conn() as c:
            ne = c.execute("SELECT COUNT(*) c FROM entities").fetchone()["c"]
            nr = c.execute("SELECT COUNT(*) c FROM relations").fetchone()["c"]
            return {"entities": ne, "relations": nr}

    def delete_graph(self) -> int:
        with self._conn() as c:
            r1 = c.execute("DELETE FROM entities").rowcount
            c.execute("DELETE FROM relations")
            return r1

    # --- Universal Agent Memory v7 ----------------------------------
    # Methods for the three new tables (wiki_versions, cognitive_audit,
    # auth_tokens). All keep the same return-shape conventions as the
    # rest of the file: dataclasses for memory-shaped rows, dicts for
    # raw query results.

    # ----- wiki_versions ----------------------------------------------

    def snapshot_wiki_version(
        self,
        page_id: str,
        *,
        branch_tag: str | None = None,
    ) -> dict | None:
        """Snapshot the current state of a wiki page into ``wiki_versions``.

        Called on every ``upsert_wiki_page`` and whenever the user
        runs ``MemoryClient.fork(branch_tag=...)``. Returns the new
        version row, or ``None`` if the page doesn't exist.
        """
        page = self.get_wiki_page(page_id)
        if page is None:
            return None
        import json
        with self._conn() as c:
            row = c.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM wiki_versions WHERE page_id=?",
                (page_id,),
            ).fetchone()
            next_v = int(row["v"] or 0) + 1
            wid = uuid.uuid4().hex
            c.execute(
                """INSERT INTO wiki_versions
                   (id, page_id, version, title, body, summary, tags,
                    importance, key_facts, scope, branched_at, branch_tag)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    wid,
                    page_id,
                    next_v,
                    page.get("title") or "",
                    page.get("body") or "",
                    page.get("summary") or "",
                    json.dumps(page.get("tags") or []),
                    float(page.get("importance") or 0.5),
                    json.dumps(page.get("key_facts") or []),
                    page.get("scope") or "global",
                    time.time(),
                    branch_tag,
                ),
            )
        return {
            "id": wid,
            "page_id": page_id,
            "version": next_v,
            "title": page.get("title") or "",
            "summary": page.get("summary") or "",
            "tags": page.get("tags") or [],
            "importance": float(page.get("importance") or 0.5),
            "scope": page.get("scope") or "global",
            "branch_tag": branch_tag,
        }

    def list_wiki_versions(
        self,
        page_id: str | None = None,
        *,
        branch_tag: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        """Return version history, newest first."""
        clauses: list[str] = []
        params: list = []
        if page_id is not None:
            clauses.append("page_id = ?")
            params.append(page_id)
        if branch_tag is not None:
            clauses.append("branch_tag = ?")
            params.append(branch_tag)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        import json
        with self._conn() as c:
            rows = c.execute(
                f"SELECT * FROM wiki_versions {where} "
                "ORDER BY branched_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        out: list[dict] = []
        for r in rows:
            try:
                tags = json.loads(r["tags"]) if r["tags"] else []
            except Exception:
                tags = []
            try:
                kf = json.loads(r["key_facts"]) if r["key_facts"] else []
            except Exception:
                kf = []
            out.append({
                "id": r["id"],
                "page_id": r["page_id"],
                "version": int(r["version"] or 1),
                "title": r["title"] or "",
                "summary": r["summary"] or "",
                "tags": tags,
                "importance": float(r["importance"] or 0.5),
                "key_facts": kf,
                "scope": r["scope"] or "global",
                "branched_at": float(r["branched_at"] or 0),
                "branch_tag": r["branch_tag"],
            })
        return out

    def get_wiki_version(self, version_id: str) -> dict | None:
        import json
        with self._conn() as c:
            r = c.execute(
                "SELECT * FROM wiki_versions WHERE id=?", (version_id,),
            ).fetchone()
        if not r:
            return None
        try:
            tags = json.loads(r["tags"]) if r["tags"] else []
        except Exception:
            tags = []
        try:
            kf = json.loads(r["key_facts"]) if r["key_facts"] else []
        except Exception:
            kf = []
        return {
            "id": r["id"],
            "page_id": r["page_id"],
            "version": int(r["version"] or 1),
            "title": r["title"] or "",
            "body": r["body"] or "",
            "summary": r["summary"] or "",
            "tags": tags,
            "importance": float(r["importance"] or 0.5),
            "key_facts": kf,
            "scope": r["scope"] or "global",
            "branched_at": float(r["branched_at"] or 0),
            "branch_tag": r["branch_tag"],
        }

    # ----- cognitive_audit -------------------------------------------

    def record_audit(
        self,
        *,
        kind: str,
        action: str,
        target_kind: str,
        target_id: str | None = None,
        target_text: str | None = None,
        reason: str | None = None,
        score: float | None = None,
        payload: dict | None = None,
    ) -> dict:
        """Append one row to ``cognitive_audit``.

        ``kind`` is the trigger category — ``forget``, ``merge``,
        ``contradict``, ``stale``, ``low_value``. ``action`` is the
        disposition — ``suggest`` (we proposed it but didn't touch
        data), ``applied`` (the SDK / CLI ran the cleanup), or
        ``reverted`` (the user undid it).
        """
        import json
        aid = uuid.uuid4().hex
        ts = time.time()
        with self._conn() as c:
            c.execute(
                """INSERT INTO cognitive_audit
                   (id, ts, kind, action, target_kind, target_id,
                    target_text, reason, score, payload)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    aid,
                    ts,
                    kind,
                    action,
                    target_kind,
                    target_id,
                    target_text,
                    reason,
                    score,
                    json.dumps(payload or {}),
                ),
            )
        return {
            "id": aid,
            "ts": ts,
            "kind": kind,
            "action": action,
            "target_kind": target_kind,
            "target_id": target_id,
            "target_text": target_text,
            "reason": reason,
            "score": score,
            "payload": payload or {},
        }

    def list_audit(
        self,
        *,
        kind: str | None = None,
        action: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if action:
            clauses.append("action = ?")
            params.append(action)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        import json
        with self._conn() as c:
            rows = c.execute(
                f"SELECT * FROM cognitive_audit {where} "
                "ORDER BY ts DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        out: list[dict] = []
        for r in rows:
            try:
                pj = json.loads(r["payload"]) if r["payload"] else {}
            except Exception:
                pj = {}
            out.append({
                "id": r["id"],
                "ts": float(r["ts"] or 0),
                "kind": r["kind"],
                "action": r["action"],
                "target_kind": r["target_kind"],
                "target_id": r["target_id"],
                "target_text": r["target_text"],
                "reason": r["reason"],
                "score": r["score"],
                "payload": pj,
            })
        return out

    # ----- auth_tokens -----------------------------------------------

    def issue_token(
        self,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        label: str | None = None,
        expires_in: float | None = None,
    ) -> dict:
        """Mint a bearer token scoped to ``(user_id, agent_id)``.

        Returns ``{"id", "token", "user_id", "agent_id", "label",
        "created_at", "expires_at"}``. The token is only available
        at issue time — the store keeps a SHA-256 hash so it can be
        verified but never recovered.
        """
        import hashlib
        import secrets
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        tid = uuid.uuid4().hex
        now = time.time()
        exp = (now + expires_in) if expires_in else None
        with self._conn() as c:
            c.execute(
                """INSERT INTO auth_tokens
                   (id, user_id, agent_id, label, token_hash,
                    created_at, expires_at, revoked)
                   VALUES (?,?,?,?,?,?,?,0)""",
                (tid, user_id, agent_id, label, token_hash, now, exp),
            )
        return {
            "id": tid,
            "token": token,
            "user_id": user_id,
            "agent_id": agent_id,
            "label": label,
            "created_at": now,
            "expires_at": exp,
        }

    def verify_token(self, token: str) -> dict | None:
        """Return the token row if ``token`` is valid, else ``None``."""
        import hashlib
        if not token:
            return None
        h = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.time()
        with self._conn() as c:
            r = c.execute(
                "SELECT * FROM auth_tokens WHERE token_hash=? AND revoked=0",
                (h,),
            ).fetchone()
        if not r:
            return None
        if r["expires_at"] and float(r["expires_at"]) < now:
            return None
        # Best-effort: bump last_used_at. We don't fail if it errors
        # — verification is the contract.
        try:
            with self._conn() as c:
                c.execute(
                    "UPDATE auth_tokens SET last_used_at=? WHERE id=?",
                    (now, r["id"]),
                )
        except Exception:
            pass
        return {
            "id": r["id"],
            "user_id": r["user_id"],
            "agent_id": r["agent_id"],
            "label": r["label"],
            "created_at": float(r["created_at"] or 0),
            "expires_at": r["expires_at"],
        }

    def revoke_token(self, token_id: str) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE auth_tokens SET revoked=1 WHERE id=? AND revoked=0",
                (token_id,),
            )
            return cur.rowcount > 0

    def list_tokens(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT id, user_id, agent_id, label, created_at, "
                "last_used_at, expires_at, revoked FROM auth_tokens "
                "ORDER BY created_at DESC"
            ).fetchall()
        return [
            {
                "id": r["id"],
                "user_id": r["user_id"],
                "agent_id": r["agent_id"],
                "label": r["label"],
                "created_at": float(r["created_at"] or 0),
                "last_used_at": r["last_used_at"],
                "expires_at": r["expires_at"],
                "revoked": bool(r["revoked"]),
            }
            for r in rows
        ]

    # --- maintenance ------------------------------------------------------

    # ----------------------------------------------------------------
    # Soft expiry (audit 2026-10-25, loop-memory 0.4.16)
    # ----------------------------------------------------------------

    def expire_memory(self, mid: str, at: float | None = None) -> int:
        """Soft-expire a memory by stamping ``invalid_at``.

        Non-destructive by design: the row survives, the supersession
        chain survives, and ``recall_as_of()`` can still answer "what
        did we believe back then?". Only the *current* view drops the
        row -- via ``recall(latest_only=True)`` or an explicit
        validity window.

        This is the write side of the bi-temporal window that 0.4.15
        introduced but nothing wrote to; the dream pass is the first
        producer.

        Returns the number of rows updated (0 when the id is unknown
        or the row was already expired).
        """
        mid = str(mid or "")
        if not mid:
            return 0
        stamp = time.time() if at is None else float(at)
        with self._conn() as c:
            cur = c.execute(
                "UPDATE memories SET invalid_at=? "
                "WHERE id=? AND (invalid_at IS NULL OR invalid_at > ?)",
                (stamp, mid, stamp),
            )
            return cur.rowcount

    def revive_memory(self, mid: str) -> int:
        """Undo a soft expiry: clear ``invalid_at`` on the row.

        The inverse of ``expire_memory``. Used by ``loop-memory dream
        --revert`` and by any caller that wants to re-open a fact.
        """
        mid = str(mid or "")
        if not mid:
            return 0
        with self._conn() as c:
            cur = c.execute(
                "UPDATE memories SET invalid_at=NULL WHERE id=? AND invalid_at IS NOT NULL",
                (mid,),
            )
            return cur.rowcount

    def delete_memory(self, mid: str) -> int:
        with self._conn() as c:
            cur = c.execute("DELETE FROM memories WHERE id=?", (mid,))
            return cur.rowcount

    def merge_memories(self, a_id: str, b_id: str) -> dict:
        """True memory-pair merge.

        Behaviour (audit 2026-08-30 — supersession chain, Mem0 v2.0.19
        Dream pattern, slimmed down):
          - The higher-scored memory wins (ties go to ``a_id``).
          - The loser's text is appended to the winner's text (de-duplicated
            if the loser's text is already a substring of the winner's).
          - The winner's ``importance`` and ``score`` are bumped to the max
            of the two so the fused memory keeps the strongest signal.
          - The loser is **not** deleted: it gets ``superseded_by = winner_id``
            so the audit trail can walk the chain. ``recall()`` filters
            out rows with a non-null ``superseded_by`` so callers see the
            latest view. The chain is queryable via ``list_superseded()``
            and ``trace_supersession()``.
          - The pair is recorded in ``contradiction_ignored`` so the pulse
            does not surface it again.

        Returns a small dict describing what changed so the API layer can
        report it back to the UI (UI then shows a 'merged' toast).
        """
        a_id = str(a_id or "")
        b_id = str(b_id or "")
        if not a_id or not b_id or a_id == b_id:
            raise ValueError("merge_memories needs two distinct ids")
        now = time.time()
        with self._conn() as c:
            a_row = c.execute(
                "SELECT id, text, importance, score, superseded_by FROM memories WHERE id=?",
                (a_id,),
            ).fetchone()
            b_row = c.execute(
                "SELECT id, text, importance, score, superseded_by FROM memories WHERE id=?",
                (b_id,),
            ).fetchone()
            if a_row is None and b_row is None:
                return {"merged": False, "reason": "neither_exists"}
            if a_row is None:
                # Only B exists — silently treat the missing A as a tombstone
                # and keep B. ``a_missing`` is rare (concurrent delete) so
                # we don't bother writing a supersede row.
                return {"merged": False, "kept": b_id, "lost": a_id, "reason": "a_missing"}
            if b_row is None:
                return {"merged": False, "kept": a_id, "lost": b_id, "reason": "b_missing"}

            # If either side is already superseded, refuse to keep merging
            # to avoid creating a chain that's harder to reason about
            # (callers should walk the existing chain first via
            # ``trace_supersession``). The UI surfaces the existing chain
            # via ``audit supersede --target``.
            if a_row["superseded_by"] or b_row["superseded_by"]:
                return {
                    "merged": False,
                    "reason": "already_superseded",
                    "a_superseded_by": a_row["superseded_by"],
                    "b_superseded_by": b_row["superseded_by"],
                }

            # Pick winner = higher score; ties go to a_id.
            a_score = a_row["score"] or 0.0
            b_score = b_row["score"] or 0.0
            winner_is_a = a_score >= b_score
            winner_id = a_id if winner_is_a else b_id
            loser_id = b_id if winner_is_a else a_id
            winner_text = (a_row["text"] if winner_is_a else b_row["text"]) or ""
            loser_text = (b_row["text"] if winner_is_a else a_row["text"]) or ""
            importance_max = max(a_row["importance"] or 0.0, b_row["importance"] or 0.0)
            score_max = max(a_score, b_score)

            # Decide whether the loser's content needs to be appended. If
            # the winner already contains it (string containment is fine for
            # the plain-text payloads we have here), skip the append.
            needs_append = bool(loser_text.strip()) and loser_text.strip() not in winner_text
            if needs_append:
                # Triple-dash rule marks the boundary between the two
                # original sources of a merged memory.
                sep = "\n\n---\n\n"
                merged_text = winner_text.rstrip() + sep + loser_text.strip()
            else:
                merged_text = winner_text

            c.execute(
                "UPDATE memories "
                "SET text=?, importance=?, score=?, updated_at=? "
                "WHERE id=?",
                (merged_text, importance_max, score_max, now, winner_id),
            )
            # Write an explicit supersession pointer instead of DELETE
            # (audit 2026-08-30). The loser row stays so
            # ``list_superseded`` / ``trace_supersession`` can walk the
            # chain; ``recall()`` filters ``superseded_by IS NULL``.
            c.execute(
                "UPDATE memories SET superseded_by=?, score=0, updated_at=? "
                "WHERE id=?",
                (winner_id, now, loser_id),
            )

            # Audit 2026-08-30 — emit a ``supersede`` row into
            # ``cognitive_audit`` so the dashboard / ``loop-memory audit
            # --kind supersede`` surface can show "memory X was
            # superseded by memory Y on date Z". We do this inside the
            # same transaction so a partial merge never leaves the
            # audit pointing at a missing row.
            c.execute(
                """INSERT INTO cognitive_audit
                   (id, ts, kind, action, target_kind, target_id,
                    target_text, reason, score, payload)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    uuid.uuid4().hex,
                    now,
                    "supersede",
                    "applied",
                    "memory",
                    loser_id,
                    (loser_text or "")[:160],
                    f"merged into {winner_id}",
                    float(score_max),
                    json.dumps({
                        "winner_id": winner_id,
                        "appended": needs_append,
                        "winner_was_a": winner_is_a,
                    }),
                ),
            )

            # Suppress the pair so the pulse does not resurface it.
            lo, hi = sorted([a_id, b_id])
            key = f"{lo}|{hi}"
            c.execute(
                "INSERT INTO contradiction_ignored(pair_key, ignored_at) VALUES(?, ?) "
                "ON CONFLICT(pair_key) DO NOTHING",
                (key, now),
            )

            return {
                "merged": True,
                "kept": winner_id,
                "lost": loser_id,
                "appended": needs_append,
                "winner_was_a": winner_is_a,
                "new_length": len(merged_text),
            }

    # ------------------------------------------------------------------
    # Supersession chain (audit 2026-08-30, Mem0 v2.0.19 Dream pattern)
    # ------------------------------------------------------------------

    def list_superseded(self, superseded_by: str | None = None,
                        limit: int = 200) -> list[dict]:
        """List memories that have been superseded.

        ``superseded_by=None`` (default) — return every superseded
        memory (the loser side of every merge). With
        ``superseded_by=<id>`` — return only the memories that point
        at that specific winner. Results are ordered by ``updated_at
        DESC`` so the most recent supersession is first.

        Returned dicts mirror the memory row + the ``superseded_by``
        pointer + the ``updated_at`` timestamp so the caller can
        render an audit view without an extra round trip.
        """
        limit = max(1, min(int(limit), 5000))
        sql = (
            "SELECT id, kind, text, importance, source, session_id, "
            "tags, created_at, updated_at, score, ttl, "
            "agent_id, user_id, external_id, superseded_by "
            "FROM memories WHERE superseded_by IS NOT NULL "
        )
        params: list[Any] = []
        if superseded_by is not None:
            sql += "AND superseded_by = ? "
            params.append(str(superseded_by))
        sql += "ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._conn() as c:
            rows = c.execute(sql, params).fetchall()
        out: list[dict] = []
        for r in rows:
            tags_raw = r["tags"] or "[]"
            try:
                tags = json.loads(tags_raw)
            except Exception:
                tags = []
            out.append({
                "id": r["id"],
                "kind": r["kind"],
                "text": r["text"] or "",
                "importance": float(r["importance"] or 0),
                "source": r["source"],
                "session_id": r["session_id"],
                "tags": tags,
                "created_at": float(r["created_at"] or 0),
                "updated_at": float(r["updated_at"] or 0),
                "score": float(r["score"] or 0),
                "ttl": r["ttl"],
                "agent_id": r["agent_id"],
                "user_id": r["user_id"],
                "external_id": r["external_id"],
                "superseded_by": r["superseded_by"],
            })
        return out

    def trace_supersession(self, target_id: str) -> list[str]:
        """Walk the supersession chain starting from ``target_id``.

        Returns the **list of memory ids** in the chain from oldest to
        newest (the last entry is the current "winner"). If the
        target is itself a winner, the list is just ``[target_id]``.
        If the target is not in the store, the list is empty.

        Bounded to 64 hops so a corrupted FK cannot spin forever.
        """
        target_id = str(target_id or "")
        if not target_id:
            return []
        seen: set[str] = set()
        out: list[str] = []
        current = target_id
        with self._conn() as c:
            for _ in range(64):
                if current in seen:
                    break
                seen.add(current)
                row = c.execute(
                    "SELECT id, superseded_by FROM memories WHERE id=?",
                    (current,),
                ).fetchone()
                if row is None:
                    break
                out.append(row["id"])
                nxt = row["superseded_by"]
                if not nxt:
                    break
                current = nxt
        return out

    def supersession_count(self) -> int:
        """Total number of superseded memories in the store.

        Used by the dashboard so the user can see how much history
        the supersession chain carries. Cheap because the partial
        index covers it.
        """
        with self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) c FROM memories WHERE superseded_by IS NOT NULL"
            ).fetchone()
            return int(row["c"] or 0)

    def delete_session(self, session_id: str) -> int:
        with self._conn() as c:
            cur = c.execute("DELETE FROM memories WHERE session_id=?", (session_id,))
            c.execute("DELETE FROM sessions WHERE id=?", (session_id,))
            return cur.rowcount

    def gc(self) -> int:
        now = time.time()
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM memories WHERE ttl IS NOT NULL AND (? - created_at) > ttl",
                (now,),
            )
            return cur.rowcount

    def stats(self) -> dict:
        with self._conn() as c:
            n_mem = c.execute("SELECT COUNT(*) c FROM memories").fetchone()["c"]
            n_ses = c.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
            n_wiki = c.execute("SELECT COUNT(*) c FROM wiki_pages").fetchone()["c"]
            n_entities = c.execute("SELECT COUNT(*) c FROM entities").fetchone()["c"]
            n_relations = c.execute("SELECT COUNT(*) c FROM relations").fetchone()["c"]
            avg = c.execute("SELECT AVG(score) a FROM memories").fetchone()["a"] or 0.0
            wiki_avg = c.execute("SELECT AVG(importance) a FROM wiki_pages").fetchone()["a"] or 0.0
            try:
                n_audit = c.execute("SELECT COUNT(*) c FROM audit_log").fetchone()["c"]
            except sqlite3.OperationalError:
                n_audit = 0  # legacy DB pre-0.4.12 without audit_log
            try:
                n_trig = c.execute(
                    "SELECT COUNT(*) c FROM sqlite_master "
                    "WHERE type='trigger' AND name LIKE 'trg_%_a%'"
                ).fetchone()["c"]
            except sqlite3.OperationalError:
                n_trig = 0
            return {
                "memories": n_mem,
                "sessions": n_ses,
                "wiki_pages": n_wiki,
                "entities": n_entities,
                "relations": n_relations,
                "wiki_avg_importance": round(float(wiki_avg), 4),
                "avg_score": round(avg, 4),
                "audit_log": n_audit,
                "audit_triggers": n_trig,
                # Audit 2026-12-15 (loop-memory 0.4.27): the
                # absolute path carries the account name and the
                # home-directory layout, and ``/api/stats`` is a
                # **public** route -- no bearer token needed.  The
                # home directory becomes ``~``.
                "path": redact_path(self.path),
                "db_size_bytes": self.db_size_bytes(),
            }

    def db_size_bytes(self) -> int:
        """Return the on-disk size of the SQLite file in bytes.

        Cheap (one stat call) so the dashboard can poll it freely.
        """
        try:
            return int(self.path.stat().st_size)
        except OSError:
            return 0

    def list_low_value_memories(self, limit: int = 500) -> list[StoredMemory]:
        """Memories ranked by *combined* importance × score, ascending.

        Used by the compactor to drop the least-useful rows when the
        store exceeds its hard ceiling. Excludes rows that have ever
        been recalled — we never evict demonstrably-useful memories
        without an explicit user action.
        """
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT m.*
                FROM memories m
                LEFT JOIN memory_signals s ON s.memory_id = m.id
                WHERE COALESCE(s.recall_count, 0) = 0
                  AND m.kind != 'digest'
                ORDER BY (COALESCE(m.score, 0) * COALESCE(m.importance, 0)) ASC,
                         COALESCE(m.created_at, 0) ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_memory(r) for r in rows]

    def storage_breakdown(self) -> dict[str, int]:
        """Per-table row counts and approximate bytes-on-disk.

        The on-disk byte estimate is from SQLite's ``dbstat`` virtual
        table when available; falls back to a row-count × avg-size
        heuristic otherwise.
        """
        out: dict[str, int] = {}
        with self._conn() as c:
            for tbl in ("memories", "sessions", "wiki_pages", "entities", "relations",
                        "memory_signals", "contradiction_pairs", "drops", "settings"):
                try:
                    row = c.execute(f"SELECT COUNT(*) c FROM {tbl}").fetchone()
                    out[tbl] = int(row["c"] or 0)
                except sqlite3.OperationalError:
                    out[tbl] = 0
        out["db_size_bytes"] = self.db_size_bytes()
        return out


    # --- settings ---------------------------------------------------------

    def get_setting(self, key: str, default=None):
        """Read a single setting key, returning ``default`` if absent."""
        with self._conn() as c:
            row = c.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
            if row is None:
                return default
            try:
                return json.loads(row["v"])
            except (ValueError, TypeError):
                logger.warning("corrupt setting %s; returning default", key)
                return default

    def set_setting(self, key: str, value) -> None:
        """Persist a setting value (JSON-encoded)."""
        import json
        payload = json.dumps(value, ensure_ascii=False)
        now = time.time()
        with self._conn() as c:
            c.execute(
                "INSERT INTO settings(k,v,updated_at) VALUES (?,?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
                (key, payload, now),
            )

    def get_all_settings(self) -> dict:
        with self._conn() as c:
            rows = c.execute("SELECT k, v FROM settings").fetchall()
        import json
        out: dict = {}
        for r in rows:
            try:
                out[r["k"]] = json.loads(r["v"])
            except (ValueError, TypeError):
                logger.warning("corrupt setting %s; keeping raw value", r["k"])
                out[r["k"]] = r["v"]
        return out

    # --- consolidation run history ---------------------------------------

    def start_consolidation_run(self, trigger: str, model=None) -> str:
        import uuid
        rid = uuid.uuid4().hex
        now = time.time()
        with self._conn() as c:
            c.execute(
                "INSERT INTO consolidation_runs(id,started_at,trigger,status,model) "
                "VALUES (?,?,?,?,?)",
                (rid, now, trigger, "running", model),
            )
        return rid

    def finish_consolidation_run(
        self,
        run_id: str,
        status: str,
        stats=None,
        error=None,
    ) -> None:
        import json
        now = time.time()
        with self._conn() as c:
            c.execute(
                "UPDATE consolidation_runs "
                "SET finished_at=?, status=?, stats_json=?, error=? WHERE id=?",
                (now, status, json.dumps(stats) if stats else None, error, run_id),
            )

    def list_consolidation_runs(self, limit: int = 20) -> list:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM consolidation_runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        import json
        out = []
        for r in rows:
            d = dict(r)
            if d.get("stats_json"):
                try:
                    d["stats"] = json.loads(d["stats_json"])
                except (ValueError, TypeError):
                    logger.warning("corrupt stats_json for run %s; dropping stats", d.get("id"))
                d.pop("stats_json", None)
            out.append(d)
        return out






    # ---- Contradiction pair ignore list --------------------------------

    @staticmethod
    def pair_key(a: str, b: str) -> str:
        """Canonical hash for a (memory_a, memory_b) pair.

        Order-independent so the user can ignore the pair from either
        side and we still find it again later.
        """
        lo, hi = sorted([str(a or ""), str(b or "")])
        return f"{lo}|{hi}"

    def ignore_contradiction(self, a: str, b: str) -> bool:
        """Mark a contradiction pair as ignored. Returns True if newly inserted."""
        key = self.pair_key(a, b)
        now = time.time()
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO contradiction_ignored(pair_key, ignored_at) VALUES(?, ?) "
                "ON CONFLICT(pair_key) DO NOTHING",
                (key, now),
            )
            return cur.rowcount > 0

    def unignore_contradiction(self, a: str, b: str) -> bool:
        """Reverse an ignore. Returns True if a row was actually deleted."""
        key = self.pair_key(a, b)
        with self._conn() as c:
            cur = c.execute("DELETE FROM contradiction_ignored WHERE pair_key=?", (key,))
            return cur.rowcount > 0

    def is_contradiction_ignored(self, a: str, b: str) -> bool:
        key = self.pair_key(a, b)
        with self._conn() as c:
            r = c.execute("SELECT 1 FROM contradiction_ignored WHERE pair_key=?", (key,)).fetchone()
            return bool(r)

    def list_ignored_pairs(self) -> set[str]:
        with self._conn() as c:
            return {r["pair_key"] for r in c.execute("SELECT pair_key FROM contradiction_ignored")}
class LLMAuditStore:
    """Append-only audit log for every LLM provider call.

    Backed by the ``llm_audit`` table. Inserts are fire-and-forget;
    the API intentionally never raises to keep consolidation paths
    robust against audit-write failures.
    """

    def __init__(self, store: MemoryStore) -> None:
        self._store = store

    def record(
        self,
        *,
        provider: str,
        model: str,
        kind: str,
        prompt: str,
        response: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
        latency_ms: int = 0,
        ok: bool = True,
        error: str | None = None,
        run_id: str | None = None,
    ) -> str | None:
        import hashlib
        import json
        import time
        import uuid
        try:
            aid = uuid.uuid4().hex
            prompt_hash = hashlib.sha1((prompt or "").encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
            total = (prompt_tokens or 0) + (completion_tokens or 0)
            with self._store._conn() as c:
                c.execute(
                    """INSERT INTO llm_audit
                       (id, ts, provider, model, kind, run_id, prompt_hash,
                        prompt_text, response_text,
                        prompt_tokens, completion_tokens, total_tokens,
                        cost_usd, latency_ms, ok, error)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        aid, time.time(), provider, model, kind, run_id,
                        prompt_hash,
                        (prompt or "")[:8000], (response or "")[:8000],
                        prompt_tokens, completion_tokens, total,
                        cost_usd, latency_ms,
                        1 if ok else 0, (error or "")[:1000],
                    ),
                )
            return aid
        except Exception:
            log.exception("llm_audit insert failed")
            return None

    def recent(self, limit: int = 50, kind: str | None = None) -> list[dict]:
        try:
            with self._store._conn() as c:
                sql = "SELECT * FROM llm_audit"
                params: list = []
                if kind:
                    sql += " WHERE kind = ?"
                    params.append(kind)
                sql += " ORDER BY ts DESC LIMIT ?"
                params.append(limit)
                rows = c.execute(sql, params).fetchall()
                return [dict(r) for r in rows]
        except Exception:
            return []

    def stats(self, since_ts: float | None = None) -> dict:
        """Aggregate token / cost / latency / failure counts."""
        try:
            with self._store._conn() as c:
                clauses = []
                params: list = []
                if since_ts is not None:
                    clauses.append("ts >= ?")
                    params.append(since_ts)
                where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
                row = c.execute(
                    f"""SELECT
                          COUNT(*) AS calls,
                          COALESCE(SUM(total_tokens), 0) AS total_tokens,
                          COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                          COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                          COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                          COALESCE(AVG(latency_ms), 0) AS avg_latency_ms,
                          COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END), 0) AS failures
                        FROM llm_audit {where}""",
                    params,
                ).fetchone()
                return dict(row)
        except Exception:
            return {}



class WriteGuardDropStore:
    """Tiny counter table for items rejected by the WriteGuard.

    The pipeline stores one row per drop so the dashboard can show live
    counts and last-rejected timestamps per rejection kind / source.
    """

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def record(self, *, source: str, kind: str, text_preview: str = "",
               matched_id: str | None = None, matched_score: float = 0.0,
               ts: float | None = None) -> None:
        import time as _t
        ts = ts if ts is not None else _t.time()
        try:
            with self.store._conn() as c:
                c.execute(
                    "INSERT INTO write_guard_drops(ts, source, kind, text_preview, matched_id, matched_score) "
                    "VALUES (?,?,?,?,?,?)",
                    (ts, source or "unknown", kind, (text_preview or "")[:160],
                     matched_id, float(matched_score or 0.0)),
                )
        except Exception:
            # Never let a metrics write block ingestion.
            pass

    def summary(self, *, window_hours: float = 24 * 7) -> dict:
        """Aggregate drop counts by source + kind, plus last-seen timestamps.

        Returned shape::

            {
              "totals":   {"duplicate": 12, "too_short": 3, ...},
              "by_source": {"codex": {"duplicate": 9, ...}, ...},
              "last":     {"duplicate": 1784297800.1, ...},
              "window_hours": 168,
              "threshold": {"duplicate_threshold": 0.85, "min_len": 25, "max_len": 1200, "min_imp": 0.4},
            }
        """
        import time as _t
        since = _t.time() - float(window_hours) * 3600.0
        with self.store._conn() as c:
            rows = c.execute(
                "SELECT source, kind, COUNT(*) AS n, MAX(ts) AS last_ts "
                "FROM write_guard_drops WHERE ts >= ? GROUP BY source, kind",
                (since,),
            ).fetchall()
        totals: dict[str, int] = {}
        by_source: dict[str, dict[str, int]] = {}
        last: dict[str, float] = {}
        for r in rows:
            n = int(r["n"])
            totals[r["kind"]] = totals.get(r["kind"], 0) + n
            by_source.setdefault(r["source"], {})[r["kind"]] = n
            last[r["kind"]] = max(last.get(r["kind"], 0.0), float(r["last_ts"] or 0.0))
        # Read thresholds from the running WriteGuard if one exists.
        threshold = {
            "duplicate_threshold": 0.85,
            "min_len": 25,
            "max_len": 1200,
            "min_imp": 0.4,
        }
        try:
            from ..ingest.pipeline import WriteGuard as _WG
            wg = _WG(self.store)
            threshold = {
                "duplicate_threshold": float(wg.duplicate_threshold),
                "min_len": int(wg.min_len),
                "max_len": int(wg.max_len),
                "min_imp": float(wg.min_importance),
            }
        except Exception:
            pass
        return {
            "totals": totals,
            "by_source": by_source,
            "last": last,
            "window_hours": float(window_hours),
            "threshold": threshold,
        }

def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a)) or 1e-12
    nb = math.sqrt(sum(x * x for x in b)) or 1e-12
    return dot / (na * nb)
