# Architecture

A short map of the codebase so new contributors (and future you) can find their
way around without grepping 8,000 lines of Python.

## Layered view

```mermaid
flowchart TD
    CLI[cli/] --> Engine[engine/]
    CLI --> Storage[storage/]
    CLI --> Ingest[ingest/]
    CLI --> Serve[serve/]
    Engine --> LLM[llm/]
    Engine --> Memory[memory/]
    Engine --> Storage
    Serve --> Engine
    Serve --> Storage
    Serve --> Jobs[jobs/]
    Serve --> Graph[graph/]
    Jobs --> LLM
    Jobs --> Storage
    Jobs --> Embed[backends/]
    Graph --> Storage
    Ingest --> Storage
    Ingest --> Embed
    Security[security/] --> Storage
    MCP[mcp/] --> Storage
    MCP --> Engine
    SDK[sdk.py + sdk_extensions.py] --> Storage
    Export[export/] --> Storage
    Jobs --> Graph
```

## Subpackage responsibilities

- **`engine/`** — the core loop. `LoopEngine` drives a turn (read short-term,
  decide what to remember, write to long-term). Pure logic; talks to LLM and
  embedder only.
- **`memory/`** — dataclasses for `MemoryItem`, `WikiPage`, `Entity`, etc. The
  vocabulary of the system.
- **`storage/`** — `MemoryStore`: SQLite-backed persistence. Single source of
  truth for sessions, memories, entities, relations, wiki pages, settings,
  pipeline runs, signals.
- **`backends/`** — pluggable embedders (hashing, sentence-transformers) and
  vector stores (in-memory, Chroma).
- **`llm/`** — `LLMClient` protocol + providers (OpenAI-compatible, Anthropic,
  Ollama, rule-based fallback) and a validated `default_config()` shape.
- **`ingest/`** — convert external transcript formats (Codex, Claude, Hermes,
  generic JSONL) into the common `IngestedSession` and run them through the
  `MemoryPipeline`.
- **`jobs/`** — background work. `Consolidator` (rescore + gc + dedupe),
  `LLMConsolidator` (LLM-driven cleanup), `EvolutionConsolidator` (5-stage
  pipeline), `ConsolidatorScheduler` (APScheduler-based runner), plus v7
  semantic graph scoring and cognitive sleep cleanup.
- **`graph/`** — entity/relation extraction and the read-side `KnowledgeGraph`.
- **`serve/`** — FastAPI app and helpers. `app.create_app()` wires ~40 routes
  to handlers in `handlers.py`. `watcher.py` polls the filesystem for new
  transcripts.
- **`cli/`** — `main.main(argv)` is a 1-line dispatcher; each subcommand lives
  in `cli/commands/` (read / write / serve / hooks / graph / cognitive). The
  positional `export <dir>` form writes a v7 bundle; the legacy `export
  --out <file> [--q <query>]` form remains available.
- **`mcp/`** — stdio MCP server exposing `recall`, `list_wiki`, `get_wiki`,
  `ask`, `inject`, memory write tools, semantic graph tools, and cognitive
  audit tools to the host LLM client.
- **`sdk.py` / `sdk_extensions.py`** — shared in-process and HTTP
  `MemoryClient` contract, namespaces, graph operations, cognitive sleep, and
  portable bundle helpers.
- **`export/`** — white-box `MEMORY.md` bundle export/import and Wiki forks.
- **`security/`** — three layers: `secrets.py` is the local secret
  storage abstraction backed by `~/.loop_memory/secrets.json` with mode
  `0600`; `transport.py` (0.4.21) is the client-side transport guard
  that refuses to send memory data over a plaintext connection to a
  non-loopback host, and refuses unsafe redirects; `hostguard.py`
  (0.4.24) is the **server-side** guard that answers a request only
  when its `Host` header names this machine, so a remote website that
  rebinds its domain to `127.0.0.1` cannot drive the local API.
- **`examples/`** — `demo.py` end-to-end smoke test used by CI.

## The 5-stage evolution pipeline

`jobs.evolution.EvolutionConsolidator` runs the dashboard's main visual loop:

1. **Stage 1 — Signal-Aware Scoring**: blend importance with recall_count and
   feedback, so "what the user actually uses" floats up. When the recall
   query is **1–2 tokens** (`MemoryStore.recall()` `short_query` branch, since
   0.4.4) an extra `recall_count` weight nudges a memory the user has
   surfaced before over a substring-only match, capped at +30 percent.
   3+ token queries are unchanged. See `tests/test_short_query.py` (5 cases).
2. **Stage 2 — Semantic Batching**: greedy cosine clustering into ≤
   `CLUSTER_MAX` buckets (fallback: hashed embeddings).
3. **Stage 3 — Per-Cluster Distillation**: ask the LLM for a 1-sentence
   summary, refined importance, and a keep / drop / rewrite plan.
4. **Stage 4 — Hierarchical Wiki Synthesis**: roll cluster summaries into
   user-profile dimensions (preferences / decisions / projects / domain /
   feedback), merging with existing wiki pages by slug.
5. **Stage 5 — Evolution Memo**: persist what changed so the next run can
   re-prompt with the user's evolving preferences.

The rule-based synthesizer is the safety net: if the LLM is missing or
returns junk, the dashboard still shows real wiki content (with topic-aware
slugs and recorded evidence_ids for drill-down).

### Storage hot paths worth knowing

- `MemoryStore.get_signals(memory_ids)` — batched `memory_signals` fetch
  that replaced the per-id N+1 in the recall path. Called once per
  ranked result page; safe to pass any size (returns a `dict[memory_id]`,
  defaults to zeros for ids that have no row yet).
- `MemoryStore.top_signals(kind, limit)` — top-N by `recall_count` /
  `positive` / `negative`. The dashboard's "most recalled" widget and
  the wiki distillation prioritisation both call this.

### Cognitive sweep observability

`loop_memory/jobs/cognitive.py::cognitive_sleep` is the only job that
may run for minutes on a large store. Each stage writes its elapsed
ms into `CognitiveReportView.stages`; a deadline (`deadline_seconds`)
short-circuits with `aborted=True` + `abort_reason` naming the slow
stage. The HTTP body, the in-process SDK and the CLI all share the
same view — no second JSON shape to maintain.



## Subject keys, latest-only recall + the dream pass (audit 2026-10-25, loop-memory 0.4.16)

### Subject keys — a fact has a slot

A flat memory log cannot answer "what is the current value of X?"
without a second ranking pass over every version. 0.4.16 gives a memory
an optional **subject key**: the logical slot it occupies.

```
memories.subject_key TEXT        -- NULL = standalone fact
idx_mem_subject_key               -- partial index, only keyed rows
```

Two rows sharing `(subject_key, agent_id, user_id)` are two *versions*
of one fact. The write path makes the new row live and supersedes the
previous one — **inside the same namespace**, and **in fact-time
order** (audit 2026-11-22, loop-memory 0.4.23):

```sql
-- the live rows of this slot, in this namespace only
SELECT id, COALESCE(valid_at, created_at) AS fact_time
FROM memories
WHERE superseded_by IS NULL AND subject_key = :key
  AND agent_id IS :agent AND user_id IS :user;

-- the newcomer wins the slot when its fact time is not older
UPDATE memories SET superseded_by = :new_id WHERE id = :older_id;
-- and loses it when it is: the live row keeps the slot
UPDATE memories SET superseded_by = :live_id WHERE id = :new_id;
```

Two rules changed here, both about *which* row owns the slot:

* **The namespace is matched exactly.** The old predicate carried a
  second branch — "or the row is global and the caller has no
  `user_id`" — so an agent-scoped write superseded a *global* row of
  the same slot, and an agent write with the same text as a global
  row collapsed onto it and overwrote it. The global namespace
  `(NULL, NULL)` is now a namespace like any other.
* **The slot is ordered by fact time**, `COALESCE(valid_at,
  created_at)`, not by arrival. A fact that arrived late but happened
  earlier is recorded as the historical version instead of replacing
  the newer conclusion. `_filter_latest_only()` picks the winner by
  the same key, so the read side and the write side agree.

No row is deleted, so `recall_as_of()` still answers "what did we
believe last week?". The content-hash dedup path is slot-aware too —
two *different* slots holding the same text stay two rows, otherwise a
slot would silently swallow another one — and namespace-aware too, for
the same reason the supersession is.

### Latest-only recall

`recall()` / `recall_hybrid()` accept `latest_only=False`. When set,
`_filter_latest_only()` collapses the result in three layers:

```mermaid
flowchart TD
    HITS[ranked memory hits] --> R1{Rule 1: validity window<br/>contains now?}
    R1 -- no --> DROP1[drop]
    R1 -- yes --> R2{Rule 2: subject_key set?}
    R2 -- no --> R3[Rule 3: near-duplicate<br/>clustering]
    R2 -- yes --> LOOKUP[newest LIVE row<br/>for the slot, in the store]
    LOOKUP -- is this hit the winner? --> R3
    LOOKUP -- no --> DROP2[drop: a stale version<br/>never wins on score alone]
    R3 --> OUT[one answer per fact]
```

Rule 2 looks the winner up **in the store**, not in the candidate list.
That is the important detail: a superseded version must not come back
just because it happened to match the query better than the current one.

The default (`latest_only=False`) is unchanged — the 0.4.15 contract is
"plain recall returns everything unless the caller asks for a validity
window". `latest_only` is the *opt-in* "current truth" view.

### The dream pass

`loop_memory/jobs/dream.py` is the sleep-time consolidation pass. It
is deterministic, zero-dependency and **non-destructive**:

```mermaid
flowchart LR
    CAND[live candidate rows<br/>oldest first] --> DECAY[rescore_all<br/>half-life decay]
    DECAY --> FORGET{stage: forget}
    FORGET --> UTIL[utility = 0.45*importance<br/>+ 0.30*usage + 0.25*recency]
    UTIL --> PAST{past deadline?}
    PAST -- no --> CONSOL
    PAST -- yes --> HIGH{utility >= threshold?}
    HIGH -- yes --> KEEP[protect: report, keep]
    HIGH -- no --> EXPIRE[soft expiry:<br/>invalid_at = now]
    EXPIRE --> CONSOL[stage: consolidate]
    CONSOL --> MERGE[near-duplicate merge<br/>via merge_memories]
    MERGE --> AUDIT[record_audit]
    AUDIT --> REPORT[DreamReport]
```

Why utility and not age: "In Defense of Forgotten: TTL-aware Memory
for Long-Horizon Agents" (arXiv 2605.27366) argues that eviction should
be utility-aware. A fact that is old but surfaced every session is worth
more than a fact that is recent but never used. The blend keeps
*importance* dominant, gives *usage* real weight, and uses *recency*
only as a tie-breaker.

Why soft expiry and not DELETE: `cognitive_sleep --apply` deletes stale
rows outright, which destroys the history the audit trail and
`recall_as_of()` depend on. `expire_memory()` stamps `invalid_at`
instead — the row leaves the current view (via `latest_only` or an
explicit validity window) but stays queryable forever.

### Supersession hygiene in the hybrid path

Until 0.4.16 the hybrid recall path did not filter `superseded_by`:
the BM25 channel, the LIKE fallback and the semantic channel all
returned both versions of a superseded fact, contradicting the contract
`recall()` has always had. All three channels now exclude superseded
rows — which is also what makes `latest_only` correct on the path the
CLI, the MCP server and the dashboard actually use.

## Namespace isolation in the retrieval pipeline (audit 2026-11-15, loop-memory 0.4.22)

Every memory row carries an optional `(agent_id, user_id)` pair — the
*namespace*. A row with both `NULL` is **global** (the ingest
pipeline, the consolidator and the dream job all write global rows);
a row that names a namespace belongs to it.

The namespace predicate is applied **inside the SQL of every retrieval
channel**, not on top of the fused answer:

| Channel | Entry point | Where the predicate lands |
| --- | --- | --- |
| BM25 (FTS5) | `storage/retrieval.py::bm25_search` | the `MATCH` query **and** the `LIKE` backstop |
| Semantic | `storage/sqlite_store.py::search_by_embedding` | the `SELECT ... WHERE` |
| Entity | `storage/sqlite_store.py::search_memories_by_entity_names` | the `WHERE` on the joined query |
| Legacy | `storage/sqlite_store.py::recall` | the `WHERE` on the memories query |
| Bi-temporal | `storage/sqlite_store.py::recall_as_of` | the `WHERE` on the memories query |

All of them build the predicate from one helper,
`storage/sqlite_store.py::_scope_clause`, so the rule cannot drift
between channels:

```sql
(agent_id IS NULL OR agent_id = :agent_id)
AND (user_id  IS NULL OR user_id  = :user_id)
```

Because the predicate is in the query, the `LIMIT` counts only the
caller's own rows — before 0.4.22 the filter ran after the `LIMIT`,
so a foreign namespace could spend the whole result budget and a
scoped caller could get zero hits.

`recall_hybrid()` fuses the three channels with RRF and trims the
result to `limit`. Because every channel is scoped, the fused
ranking only ever contains rows the caller may see.

The surfaces that expose it: `GET /api/v1/recall`,
`GET /api/recall`, the MCP `recall` tool (scoped to
`LOOP_MEMORY_AGENT_ID` / `LOOP_MEMORY_USER_ID`), the SDK clients
(a client bound to a namespace reads from it), and
`loop-memory recall --agent-id … --user-id …`.

Full contract: `docs/namespace-isolation.md`.

## Namespace isolation in the write path (audit 2026-11-22, loop-memory 0.4.23)

The retrieval predicate above is the *read* half of the namespace
model. The *write* half lives in `MemoryStore.upsert_memory()`, and
it is where two of the four defects fixed in 0.4.23 sat.

**A write may only touch its own namespace.** The namespace is the
pair `(agent_id, user_id)`, compared with SQLite's null-safe `IS`:

| Path | Namespace predicate (0.4.23) |
| --- | --- |
| `external_id` re-route | `agent_id IS :agent AND user_id IS :user` |
| content-hash dedup | `agent_id IS :agent AND user_id IS :user` |
| subject-key supersession | `agent_id IS :agent AND user_id IS :user` |

Before 0.4.23 all three carried a second branch — `OR (agent_id IS
NULL AND user_id IS NULL AND :user IS NULL)` — which matched the
**global** rows for every caller that had an agent but no user. An
agent write could therefore supersede a global row of the same slot,
or collapse onto a global row with the same text and overwrite it.
The global namespace `(NULL, NULL)` is now matched by the same rule
as every other namespace.

**A slot is ordered by fact time.** The live version of a
`(subject_key, agent_id, user_id)` slot is the one with the greatest

```
fact_time = COALESCE(valid_at, created_at)
```

not the one that was written last. A write whose fact time is older
becomes the historical version and the live row keeps the slot.
`_filter_latest_only()` picks the winner by the same key, so the read
side and the write side cannot disagree.

For the fact time to be meaningful it has to survive the surface, so
`POST /api/v1/memories` now stores the `created_at` it already
validated (the batch route and the SDK always did), and
`POST /api/v1/memories:batch` gained `subject_key` so a slot can be
written in bulk.

Full contract: `docs/namespace-isolation.md`.

## Lexical ranking + the retrieval-quality benchmark (audit 2026-11-01, loop-memory 0.4.18)

### Why the lexical channel was re-written

`memories_fts` / `wiki_fts` are FTS5 mirrors with the `trigram`
tokenizer, and the FTS5 mirror is what SQLite's `bm25()` scores.
`bm25()` computes the classic inverse document frequency

```
idf = log( (N - n + 0.5) / (n + 0.5) )
```

and **clamps every non-positive idf to `1e-6`**. The clamp exists so
a score can never go positive, but it puts a cliff in the middle of
the ranking: a term in 49 % of the corpus keeps a real idf, a term in
51 % of the corpus loses ~40 000× of weight. With trigram
tokenisation this is the *normal* case for CJK, and the symptom was
the 0.4.15 evidence chain reporting `bm25: 0.0`.

The channel is therefore split in two, and the split is the point:

| Stage | Module | Job |
| --- | --- | --- |
| **Recall** | `retrieval.bm25_search` (FTS5 `MATCH` + `_like_fallback`) | decides *which* documents are retrievable — unchanged by 0.4.18 |
| **Ranking** | `lexical.score_documents` | decides *in which order* they come back and *what score* is published |

`lexical.py` computes a textbook BM25 (`k1 = 1.2`, `b = 0.75`) with
the Lucene / BM25+ idf `log(1 + (N - n + 0.5) / (n + 0.5))`, which is
strictly positive for every term, so the scale cannot collapse. It
also promotes **exact substring matches** ahead of bag-of-trigrams
matches (the rule `rohitg00/agentmemory` shipped in v0.9.31).

The corpus statistics come from the FTS mirror that is already
indexed — `COUNT(*)` and `AVG(LENGTH(...))` over the mirror, and one
`UNION ALL` statement for the per-term document frequencies — so the
extra cost is a handful of small queries plus a `str.count` pass over
the candidate pool, not a scan of the corpus. All three share a
single SQLite connection (opening one costs ~0.45 ms on a
2 509-memory store). Measured cost: **+1.7 ms to +3.0 ms** per
`recall_hybrid()` call.

### The benchmark

`loop-memory bench` scores the lexical channel against a fixed,
versioned fixture (`loop_memory/bench/fixtures/default.json`,
revision 2) and reports `recall@1` / `recall@3` / `recall@5`,
`MRR@10` and `nDCG@10`. Every report carries the fixture's revision
and the SHA-256 of its bytes, so a number always says which corpus it
came from.

The run is offline — no provider API is called — and it builds its
store in a throwaway directory, so it is safe to run as a
regression test. The report also carries the **raw** FTS5 score next
to the repaired one, and the fixture deliberately keeps one query
whose every term is clamped, so the degenerate-scale detector keeps
firing and the defect stays visible.

## Packaging: what actually reaches the user (audit 2026-11-01, loop-memory 0.4.19)

The repository is not the distribution. A file that is not declared as
**package data** exists on GitHub and in a source checkout, and is
silently absent from the wheel.

Two directories carry data:

| Package | Pattern | Contents |
| --- | --- | --- |
| `loop_memory` | `py.typed` | the PEP 561 marker |
| `loop_memory.serve.static` | `**/*.html`, `**/*.css`, `**/*.js`, `**/*.json`, `**/*.svg` | the whole dashboard: `index.html`, both stylesheets, the Vue application, the `en`/`zh` translation payloads, the logo SVGs |
| `loop_memory.bench` | `fixtures/*.json` | the pinned benchmark fixture |

The patterns are **recursive globs matched per package**, so a new
asset is picked up without editing `pyproject.toml`.

Why this needed a test. The 0.4.18 declaration was a single line —

```toml
loop_memory = ["py.typed", "serve/static/*.html"]
```

`serve/static/*.html` is not recursive, so it matched `index.html`
and nothing else. The published wheel shipped **2** data files out of
**32**, and a `pip install loop-memory` produced a server that answered
`GET /` with `200` while every asset the page needs returned `404` —
a blank dashboard — and a `loop-memory bench` that raised
`FileNotFoundError`. The i18n injection in `GET /` degraded
gracefully, which is exactly why the breakage was silent.

Two build-time caches make it easy to write a test that passes for the
wrong reason:

- `loop_memory.egg-info/SOURCES.txt` caches the file list, and
- `build/lib` holds the copy that actually gets packaged.

So `tests/test_packaging_2026_11_01.py` copies the build inputs into a
pristine directory before building. It then asserts that every
non-Python file in the package tree is inside the wheel and the sdist,
unpacks the wheel, and runs the benchmark out of it — the way a PyPI
install does. All 8 cases fail against the 0.4.18 declaration.

The test reads `pyproject.toml` **without a TOML library**:
`tomllib` is stdlib only from Python 3.11 and the project supports
3.10. The first version of the check used `tomllib`, and the 3.10 CI
job failed while 3.11 and 3.12 passed — a bug that only the oldest
supported interpreter can see. The table is now parsed directly, and
a case runs the check with `tomllib` blocked at the import system
level so the 3.10 path is exercised everywhere.

## Bi-temporal validity + content-hash dedup (audit 2026-10-18, loop-memory 0.4.15)

The `memories` table carries three new columns that turn the store
from a flat log into a time-aware knowledge base:

- `content_hash TEXT` — SHA-256 of normalised text. The
  `idx_mem_content_hash` partial index keeps dedup O(1). New
  `upsert_memory(dedup=True)` collapses byte-identical pushes to a
  single row even when `external_id` is None.
- `valid_at REAL` — epoch the memory becomes active. Defaults to
  `created_at` so existing callers see no behaviour change.
- `invalid_at REAL` — epoch the memory expires. `NULL` means still
  open-ended (the common case); a non-null value softly expires the
  memory without DELETEing it so the audit trail stays intact.

The `validity_clause(as_of_ts)` helper builds the SQL guard:

```sql
AND (m.valid_at IS NOT NULL AND m.valid_at <= ?  -- as_of
     AND (m.invalid_at IS NULL OR m.invalid_at > ?))  -- as_of
```

This is wired into `recall()` (WHERE clause) and `recall_hybrid()`
(post-fusion filter in `_hydrate_memories()`), gated on an optional
`as_of_ts` parameter — when `None`, the legacy "everything" behaviour
is preserved so every existing caller is unchanged. `recall_as_of()`
still walks the supersession chain for the explicit bi-temporal
question "what did we know at time T?"; the new `as_of_ts` is the
cheap "is this memory still in its validity window at time T?"
companion.

### Hybrid recall + evidence chain

```mermaid
flowchart LR
    Q[Query] --> BM25[bm25_search<br/>FTS5 + LIKE fallback]
    Q --> SEM[search_by_embedding<br/>optional]
    Q --> ENT[search_memories_by_entity_names<br/>optional]
    BM25 --> RRF[fuse_rrf_with_channels<br/>k=60]
    SEM --> RRF
    ENT --> RRF
    RRF --> HYDR[_hydrate_memories<br/>+ as_of_ts validity filter]
    HYDR --> EV[evidence:<br/>{field, value, weight}]
    EV --> OUT[RecallHit]
```

`fuse_rrf_with_channels` (audit 2026-10-18) is a strict superset of
the original `fuse_rrf`: same RRF math + per-channel score
breakdown so each hydrated hit carries `evidence: [{field, value,
weight}]` describing which channels contributed. The pre-existing
`fuse_rrf` is unchanged — callers that want the minimal payload
keep using it.

### `@agent_memory` decorator

```mermaid
flowchart LR
    CALL[Wrapped callable invoked] --> REC[recall_hybrid<br/>as_of_ts=None]
    REC --> KW{memory_context kwarg<br/>declared?}
    KW -- yes --> INJ[inject memory_context]
    KW -- no --> SKIP[drop recall]
    INJ --> BODY[body runs]
    SKIP --> BODY
    BODY --> STORE[upsert_memory kind=interaction]
    STORE --> RET[return value<br/>dict gets memories attached]
```

`loop_memory.decorators.agent_memory(store, agent_id=, limit=)` is
the one-line adoption shortcut. The decorator survives both store
read failures and store write failures — neither can break the
wrapped call.

## Transport security for remote clients (audit 2026-11-08, loop-memory 0.4.21)

`loop_memory/security/transport.py` is the client-side half of the
security model; `loop_memory/security/secrets.py` holds the *storage*
of secrets and `loop_memory/privacy/` holds the redaction that keeps
secrets out of the rows. Neither of those protects the wire, so a
third layer exists:

| Layer | Module | Job |
| --- | --- | --- |
| Content | `loop_memory/privacy/` | redact secrets before a row is written |
| Storage | `loop_memory/security/secrets.py` | keep provider API keys out of the DB |
| **Transport** | **`loop_memory/security/transport.py`** | **keep the payload out of a cleartext socket** |

The rule is about the **destination**, not the scheme:

```
https://memory.example.com   -> allowed
http://127.0.0.1:7767        -> allowed   (loopback: never leaves the host)
http://memory.example.com    -> REFUSED   (plaintext to a remote host)
http://0.0.0.0:7767          -> REFUSED   (a wildcard bind is not loopback)
https://u:pw@memory.example  -> REFUSED   (credentials leak into logs)
```

`assert_secure_transport()` runs at **construction** time, so a
misconfiguration surfaces before any data moves. The escape hatch
(`allow_insecure=True`, or `LOOP_MEMORY_ALLOW_INSECURE=1`) exists for
a private tunnel or a VPN'd LAN and is never silent — it warns.

Two redirect rules ride on the same opener, because `urllib` follows
redirects by default and **replays the `Authorization` header** onto
the redirect request:

* no `https://` -> `http://` downgrade (it would undo the TLS
  guarantee one hop from the server);
* no cross-origin redirect while a bearer token is attached (it would
  hand the token to another host).

The server-side half is a *doctor* check rather than a hard refusal,
because a TLS terminator in front of the box is a legitimate
deployment: `loop-memory serve` records its bind address in the
`loop_memory_serve_bind` setting, and `plaintext_exposure` reports a
non-loopback bind as a warning.

The full contract is in [docs/transport-security.md](./transport-security.md).

## The host guard (audit 2026-11-30, loop-memory 0.4.24)

`loop_memory/security/hostguard.py` is the server-side half of the
security model. `transport.py` decides whether a *client* may send
memory data over the wire; the host guard decides whether the *server*
answers a request at all.

The threat is **DNS rebinding**. `loop-memory serve` binds to
`127.0.0.1`, which is a network boundary but not a browser one: a
remote site can point its own domain at the loopback interface, and the
browser then sends

```
Host: evil.example.com:7767
Origin: http://evil.example.com:7767
```

Loop Memory's CSRF guard compared `Origin` with `Host`. Both come from
the client, so the guard read the request as same-origin. The read leg
was the damaging one — the CSRF guard only ran on state-changing
methods and `GET /api/memories` is a *public* path, so a rebound `GET`
returned the whole store even with a bearer token configured.

The guard is a middleware in `serve/app.py`, registered **after** the
static-cache middleware and therefore **inside** it but **outside**
everything that matters: it runs before the auth check, before the CSRF
check and before any route. Starlette runs the last-registered
`@app.middleware("http")` outermost, so the effective order is

```
request
  │
  ├─ _static_cache_headers <-- Cache-Control for /static/*
  ├─ _host_guard           <-- 403 "Host not allowed"   (0.4.24)
  ├─ _auth_middleware      <-- bearer token (non-public paths)
  ├─ _security_headers     <-- CSP / nosniff / frame-options
  ├─ CORS
  └─ route
```

The CSRF check lives *inside* `_auth_middleware`, so a rebound request
is refused by the host guard before the CSRF guard can be fooled by a
matching `Origin` / `Host` pair.

The policy, in order:

| `Host` header | answer |
| --- | --- |
| empty | allowed (HTTP/1.0) |
| in the operator's `loop_memory_allowed_hosts` | allowed |
| `localhost` / `*.localhost` | allowed |
| a loopback or unspecified address of this machine | allowed |
| one of this machine's own names (hostname, short name, FQDN, `getaddrinfo()`) | allowed |
| any other **dotted** name (a public domain) | **refused** |
| any other **single-label** name | allowed for a non-browser client, refused for a browser request (`Sec-Fetch-*`) |

The machine's own names are resolved once and cached for 60 seconds
(`machine_host_names()`), so the guard does not hit the resolver on
every request.

Two details worth knowing:

* the security headers were extracted into a shared
  `_apply_security_headers()` helper, because the 401 / 403 early-exit
  paths used to answer **without** them;
* the operator's allow-list is read from the `settings` table only for
  a request that is *about to be refused* — a normal request never
  touches it.

`GET` / `PUT` / `DELETE /api/admin/allowed-hosts` manage the list, and
`loop-memory doctor` reports it as the `host_guard` check. The full
contract is in [docs/api.md](./api.md#the-host-guard-0424) and in
[SECURITY.md](../SECURITY.md#dns-rebinding-0424).

## One namespace rule on every surface (audit 2026-11-30, loop-memory 0.4.24)

The namespace is normalised **once**, in the store, and every surface
spells it the same way:

| argument | meaning |
| --- | --- |
| **absent** | the surface's own session identity (the SDK's default `agent_id`, the MCP server's `LOOP_MEMORY_AGENT_ID`) |
| **explicitly empty** (`""`, whitespace) | the **global** namespace |

`loop_memory/storage/sqlite_store.py::_normalise_namespace()` turns
`None`, `""` and whitespace into `None` — the global namespace — on the
way *in*, so an invisible namespace can never be created. The exact
lookups (`find_memory_by_external_id()`, `list_memories()`) match it
with `_namespace_filter()`, which is null-safe and also reaches the
rows an older release stored with a literal empty string.

`loop_memory/mcp/__init__.py::_ns_arg()` keeps the *absent* and the
*explicitly empty* apart for the MCP tools: `arguments.get(name) or
ctx` would have collapsed them, and the caller would have got the
session's private namespace when it asked for the shared one.

The full contract is in
[docs/namespace-isolation.md](./namespace-isolation.md#the-namespace-rule-audit-2026-11-30-loop-memory-0424).

## Every row reachable, every fact distinct (audit 2026-12-07, loop-memory 0.4.25)

Two defects, one theme: an answer has to be **reachable**, and the answer
you get back has to be the answer you asked for.

### The cursor boundary is a total key

`MemoryStore.list_memories_cursor()` backs `GET /api/memories/page`. It
paginates by **cursor**, not by offset, so a row inserted between two
pages cannot shift the pages around it. But the cursor itself was
incomplete: it compared and ordered by `created_at` alone.

```sql
-- before 0.4.25
WHERE created_at < ?          -- before_id
ORDER BY created_at DESC LIMIT ?
```

`created_at` is **caller-settable** (`remember(created_at=…)`,
`POST /api/v1/memories`), so a batch of rows can share one timestamp.
With a single-column cursor the page boundary lands *inside* that tie
group, and the rows of the group that sort after the boundary are
returned by **no page at all** — ten tied rows walked to three.

The boundary is now the **composite key** `(created_at, id)`:

```sql
-- after 0.4.25
WHERE created_at < ? OR (created_at = ? AND id < ?)
ORDER BY created_at DESC, id DESC LIMIT ?
```

`id` is the primary key, so the order is **total**: every row has
exactly one position, and "strictly before the boundary" agrees with
the ordering by construction. A walk now visits every row exactly
once — with ties, with unique timestamps, and with rows inserted
between pages. The composite index `idx_mem_created_id` serves it
without sorting the tie group at query time.

The wire contract is unchanged: the cursor is still a memory id
(`before_id` / `after_id` / `next_before_id` / `next_after_id`).

### Identity is not the recall tokenizer

Rule 3 of `_filter_latest_only()` — and the write-side near-duplicate
stage of the dream pass — fold rows that say the same thing. They used
to decide that with the **recall tokenizer**, which is tuned for
matching a short query against a long document: it drops every token
shorter than two characters and has no notion of punctuation.

So `"retries > 0 means the request failed"` and `"retries < 0 means the
request failed"` tokenise identically (Jaccard **1.0**) and the fold
kept the newer one. The agent asked "when do retries happen?" and was
answered with a fact about a condition that never holds — silently.
The dream pass went further and marked the losing row **superseded**.

Identity now has its own vocabulary, in
`loop_memory/storage/identity.py`:

| helper | what it produces |
| --- | --- |
| `comparison_operators(text)` | `>=` `<=` `!=` `=` `<` `>` as standalone tokens (`==` → `=`, `<>` → `!=`) |
| `numeric_literals(text)` | every numeric literal, normalised (`5` = `5.0`, `007` = `7`) |
| `claim_signature(text)` | the two together — the **veto key** |
| `identity_tokens(text, base_tokens)` | the caller's tokens **plus** the comparison operators |

Two rows may only be folded into one fact when their **claim
signatures are equal**. A different operator (`>` vs `<`) or a
different number (`0` vs `5`) means the rows make different claims,
and no amount of prose similarity can fold them together.

The recall tokenizer is deliberately left alone: it serves LIKE/BM25
matching, where dropping short tokens and punctuation helps, and
changing it would move every lexical-ranking baseline (audit
2026-11-01, loop-memory 0.4.18). Identity gets its own vocabulary
instead of borrowing the recall one.

## The filter is in the query (audit 2026-12-15, loop-memory 0.4.26)

Four defects, one theme: *a filter belongs in the query, a page must
reach every row, a backup must survive a failed replacement, and two
surfaces that answer the same question must answer it the same way.*

### The read route filters in SQL

`GET /api/memories` used to ask the store for the newest
`limit * 4` rows of **any** source, drop the ones that did not match
in Python, and truncate the rest to `limit`:

```python
# before 0.4.26
rows = store.list_memories(..., limit=limit * 4)   # newest of ANY source
rows = [r for r in rows if (r.source == source)]   # filter in Python
rows = rows[:limit]
```

A store whose newest rows came from another watcher answered
`?source=codex` with **no rows at all** while hundreds of matching
rows sat further down. The `session_id` filter was left out of the
query entirely on that branch and re-applied on top afterwards, so
the page was truncated twice.

Both filters are query parameters now, and `limit` is clamped to
1..500 like every other read route -- an unbounded `limit=-1` became
SQLite's `LIMIT -1`, which means *no limit*.

### The page reaches every row

`offset` has been on this route in the API reference since 0.3.0 and
**no code read it**: a client paging with `?limit=5&offset=5` got the
first page again, forever (FastAPI ignores unknown query parameters,
so the call looked like it worked).

`MemoryStore.list_memories()` gained an `offset` and a total order:

```sql
-- after 0.4.26
ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
```

The `id` tie-break is the same one the cursor walk uses (audit
2026-12-07, loop-memory 0.4.25), so the offset and the cursor agree
on what "the next page" means.

### The snapshot is replaced atomically

The snapshot writer built the new file under the **system** temp
directory, **unlinked the destination**, and only then moved the new
file into place. A cross-device move -- the normal case when `TMPDIR`
is on another filesystem, the usual setup on a Linux server -- is a
*copy*, and the destination was already gone by then, so a copy that
failed half way left the user with **no backup at all** and a
truncated file in its place.

The snapshot is now built in a temp directory **next to the
destination** and moved into place with `os.replace()`: one
filesystem, one atomic rename, and the archive that is already there
survives every failure up to the final instant.

### One surface, one rule: the two recall paths

Loop Memory has two recall paths -- the legacy `recall()` and the
RRF-fused `recall_hybrid()` -- and they used to answer the same
question differently:

| path | `source="codex"` | used by |
| --- | --- | --- |
| `recall()` | every watcher's memories | the **MCP server** |
| `recall_hybrid()` | only the `codex` memories | the HTTP surface, the SDK, the CLI |

The two jobs are now two arguments:

* `source` -- restrict the **memories** to one watcher. Both paths
  apply it, with the same rule (`codex/thread-1` counts as `codex`),
  before the limit. The rule lives in one place
  (`retrieval.source_matches()`), so the two paths cannot drift apart
  again.
* `wiki_scope` -- the wiki's **visibility** token (the client tokens
  `codex` / `claude` / `hermes` / `openclaw` plus `global` and
  `all`; see `loop_memory/wiki/scope.py`). It defaults to `source`,
  so every existing caller is unchanged.

The MCP tool used to send the caller's **identity** as the `source`
argument (`arguments.get("source") or ctx_agent`). An identity is not
a content filter: on the hybrid path it narrowed the shared memory
pool to one watcher, on the legacy path it did not, so the answer
depended on which path the deployment took. The identity belongs in
the namespace (`agent_id`, which was already doing that job), and the
shared memory pool stays shared -- the watchers write global rows on
purpose, so every agent benefits from what the others learned.

## What leaves the machine is less than what entered it (audit 2026-12-15, loop-memory 0.4.27)

Four defects, one theme: *the public surface must not carry more than
the caller needs, and the store has to open everywhere the project
claims to run.*

### The public routes carry no account name

The read-only routes are **public** — no bearer token is needed — and
three of them answered with absolute paths: `/api/stats` returned the
store's path, `/api/diag` returned that path plus the CLI path, and
both `/api/diag` and `/api/install-hooks` returned the
client-discovery block with every client's config path
(`~/.codex/config.toml`, `~/.claude/settings.json`,
`~/.hermes/mcp.json`) and OpenClaw's watch paths.

An absolute path carries the account name and the layout of the home
directory. The dashboard redacted it *client-side*, with a macOS-only
regex, and the tooltip carried the full path anyway.

The redaction moved to the server, in one shared place
(`loop_memory/security/redaction.py`):

| helper | what it does |
| --- | --- |
| `redact_home(path)` | the home directory becomes `~` |
| `redact_path(path)` | the home directory **and** the per-user temporary root (`<tmp>`) — on macOS the temp path carries a uid-derived hash, which identifies the account just as the home directory does |
| `redact_query(full_path)` | the query parameter **names** are kept, the values are dropped |

A path outside the home directory carries no account name and is left
alone.

### The log carries no query

`loop-memory serve` ran uvicorn with its default access log, and
uvicorn records the whole request line — query string included:

```
INFO:     127.0.0.1:57624 - "GET /api/recall?q=my%20private%20password
for%20the%20bank HTTP/1.1" 200 OK
```

Every question the user asked the store, and every substring they
searched their own memories for, was written to a plain file in
`/tmp` in cleartext.

A redacting access formatter is now installed through uvicorn's own
`log_config`, so the access log keeps working exactly as before:

```
INFO:     127.0.0.1:57624 - "GET /api/recall?q=<redacted>&limit=<redacted>
HTTP/1.1" 200 OK
```

### The store opens on an old SQLite

The FTS5 search mirror is built with the `trigram` tokenizer, which
arrived in SQLite 3.34 (2020-12-01). Older builds do not have it —
macOS 10.15 ships 3.28, macOS 11 ships 3.32, Debian 10 ships 3.31 —
and `CREATE VIRTUAL TABLE ... tokenize='trigram'` fails there with
*no such tokenizer*. The schema runs before anything else, so the
store could not be **created**, let alone opened.

The tokenizer is now chosen at run time:

```python
def fts5_tokenizer() -> str:
    if sqlite3.sqlite_version_info >= (3, 34, 0):
        return "trigram"
    return "unicode61"
```

On an older build the store falls back to word matching instead of
substring matching (the LIKE backstop still covers short CJK queries)
and everything else keeps working. The `SCHEMA` constant stays a
valid, directly executable DDL — the substitution happens on the way
into the database — and the one-shot migration compares against the
*expected* tokenizer, so a fallback build does not rebuild the mirror
on every open.

The fallback is **visible**: `loop-memory doctor` gained a
`search_tokenizer` check (the thirteenth) that reports the tokenizer
in use and warns when the mirror is not the one this build expects.

### A read route says what it applied

The two recall routes had no bound on `limit`, while every other read
route was clamped (1..500 since 0.4.26). Both now clamp the limit
and report the limit that was actually applied as `applied_limit`,
so a short answer can be told from a truncated one.

## A fact keeps its sign, a timestamp keeps its unit (audit 2026-12-21, loop-memory 0.4.28)

Four defects, one theme: *the characters that decide which question a
row answers must survive; the unit a timestamp is written in must not
decide which row is newer; a file must not be written through
someone else's link; and a page must not sort the whole table.*

### The claim signature keeps what the tokenizer throws away

The near-duplicate fold decides that two rows state the same fact by
comparing their **claim signatures** — the comparison operators and
the numbers they contain (audit 2026-12-07, loop-memory 0.4.25).
The numbers were read without their sign, so

```
"the retry budget is -1 when the queue is empty"
"the retry budget is 1 when the queue is empty"
```

had the **same** signature, the fold kept only the newer one, and the
agent was told the opposite value. The recall tokenizer drops the
sign (it has no notion of punctuation), so the signature has to carry
it:

| helper | what it carries |
| --- | --- |
| `comparison_operators(text)` | `>=` `<=` `!=` `=` `<` `>` (0.4.25) |
| `numeric_literals(text)` | the numbers **with their sign** (0.4.28) |
| `long_options(text)` | the long options, `--verbose` is not `verbose` (0.4.28) |

A sign counts only when it is attached to the digits and not
preceded by a word character, so "version-2" contributes the number 2
and "a - 1" contributes 1.

### One unit, whatever the caller passes

The timestamps a caller sets are taken at face value, so a caller
that passed milliseconds — the JavaScript `Date.now()` reflex —
stored a row a thousand times too far in the future. It sorted to the
front of every ordering, **won** the `latest_only` fold even when it
was older in reality, and lived a thousand times longer than its TTL
asked for.

The unit is normalised once, at the write boundary
(`loop_memory/storage/epochs.py`): a value that cannot be epoch
seconds is divided down until it can be, at most three steps. The
threshold is `1e11` — the year 5138 in seconds, 1973 in
milliseconds — so a far-future date in seconds is untouched.

### A bundle is not written through someone else's link

Both exporters wrote their files with `open(path, "w")`, and `open()`
**follows a symlink**. The bundle is written at predictable names
(`MEMORY.md`, `index.md`, `pages/<slug>.md`), so a symlink planted at
one of them received the content and the export wrote wherever the
link pointed.

`loop_memory/storage/atomic_write.py` writes through an unpredictable
temporary file in the same directory and then `os.replace()`s it into
place: `os.replace` **replaces** the destination path (a symlink
there is removed, not followed), the file appears whole or not at
all, and the temporary name is created with `O_EXCL` and mode `0666`
so the umask still decides the permissions.

### A page does not sort the whole table

The recall orders by `(score, importance, created_at)` and the LIKE
backstop by `(importance, created_at)`. With only single-column
indexes SQLite had no index to answer either order, so **every**
recall sorted **every matching row** into a temporary B-tree — on
disk, for every call:

```
SCAN m
USE TEMP B-TREE FOR ORDER BY
```

Four composite indexes (`idx_mem_rank`, `idx_mem_imp_rank`,
`idx_wiki_rank`, `idx_entities_rank`) answer the four orders
directly, so the recall walks the index and stops at the limit. On the
live store the common query went from 2.7 ms to 0.2 ms and the hybrid
recall from 9.2 ms to 8.0 ms; the point is not the milliseconds today
but the **disk spill**, which grows with the store.

The plans of the *other* hot queries (the list, the cursor, the slot
lookup, the signal and mention joins) were checked against the new
indexes and are unchanged — the hazard upstream ran into (#8155:
"once the database had planner statistics, that check read whole
tables") does not apply here, because Loop Memory never runs
`ANALYZE`.

## Request lifecycle

```mermaid
sequenceDiagram
    participant U as User CLI / Web UI
    participant S as FastAPI (serve/app.py)
    participant H as handlers
    participant DB as MemoryStore (SQLite)
    participant J as ConsolidatorScheduler

    U->>S: POST /api/admin/consolidate-now
    S->>J: scheduler.run_now(trigger="manual")
    J->>DB: start_pipeline_run
    J->>DB: rescore + cluster + distill
    J->>LLM: complete(...)
    J->>DB: write wiki pages, finish_pipeline_run
    J-->>S: result
    S-->>U: {queued: false, result: {...}}
```

## Configuration & secrets

- All persistent settings live in the SQLite `settings` table.
- API keys **never** land in that table — they're stored in the local
  `~/.loop_memory/secrets.json` file with mode `0600`, under a per-provider
  account name (`llm/<provider>/api_key`).
- The settings blob carries only `api_key_set: bool` + `api_key_account: str`
  as hints, so the UI can render a "key configured" badge without leaking
  the secret to disk.
- `validate_config()` is the single source of truth for clamping
  `temperature`, `max_output_tokens`, `batch_size`, etc.

## Testing

- **1283 tests across 88 files** (1283 passed / 4 skipped; all run via
  `pytest -q`), pinned by:
  - 26 new in 0.4.28 -- `tests/test_claims_epochs_and_exports_2026_12_27.py`.
    **13 of them fail against 0.4.27**, so they pin the defects rather
    than the implementation: the claim signature (the sign, the long
    option, a hyphenated word that is not a negative number), the fold
    end to end (opposite signed numbers stay apart, the 0.4.25
    operator rule and the plain paraphrase fold still behave), the
    export symlinks (both exporters, the page files, the atomic
    replacement, no leftover temporary file), the epoch unit (seconds,
    milliseconds, microseconds, nanoseconds, the fold and the cursor
    order, the session timestamps) and the recall plans (no temp
    B-tree, the rank indexes).
  - 28 new in 0.4.27 -- `tests/test_redaction_and_sqlite_compat_2026_12_21.py`.
    **13 of them fail against 0.4.26**, so they pin the defects rather
    than the implementation: the redaction helpers, the public routes
    (the stats path, the diag paths, the client config paths, and a
    sweep of *every* public route for the home directory), the
    access-log formatter (the parameter names kept, the values
    dropped), the recall limit (bounded, and the applied limit
    reported), the SQLite fallback (the store opens on a simulated
    3.32, the mirror is not rebuilt on every open, the fallback is
    recorded) and the doctor's `search_tokenizer` check.
  - 37 new in 0.4.26 -- `tests/test_read_filters_and_snapshot_2026_12_15.py`
    (27) and `tests/test_recall_channels_2026_12_15.py` (10). **23 of
    them fail against 0.4.25**, so they pin the defects rather than
    the implementation: the source filter on a page of competing
    sources, the session filter on the same branch, the documented
    `offset` (applied, counting the filtered rows, past the end,
    negative), the limit clamp (the maximum, a negative limit that
    used to mean *no limit*), the store's own `offset`, the session
    routes' limit, the snapshot's atomic replacement (a failed
    replacement keeps the old archive and leaves no partial file, no
    temp directory behind, a valid and restorable file, a nested
    destination), the foreign-file refusal, and the recall contract
    (the two paths agree, the legacy path honours the source, a
    sub-source counts as its parent, the wiki scope is its own
    argument, the MCP tool keeps the shared pool and honours an
    explicit source).
  - 24 new in 0.4.25 — `tests/test_pagination_and_identity_2026_12_07.py`:
    the cursor walk over tied timestamps (desc and asc), a page size
    that splits a tie group, mixed tie / unique timestamps, rows
    inserted between pages, the strict cursor boundary, and the HTTP
    endpoint; plus the claim identity — opposite comparison operators
    (`>` vs `<`), `!=` vs `=`, different numbers, the hybrid path,
    `latest_only` agreeing with the full recall, the plain
    near-duplicate fold still folding, and the dream pass no longer
    superseding an opposite claim. **12 of them fail against
    0.4.24** — the old fold merged the *opposite* claims and kept the
    *paraphrases* apart.
  - 37 new in 0.4.21 — `tests/test_transport_security_2026_11_08.py`
    pins the whole transport contract: the `classify_url` /
    `is_loopback_host` matrix (including `0.0.0.0` as a *wildcard
    bind*, not a loopback address), the refusal of a plaintext remote
    host, the explicit opt-in and its warning (parameter **and** env
    var), the embedded-credential refusal, the `Authorization` header
    on the wire against a real loopback server, the token never
    leaking into an error message, both redirect refusals plus the
    same-origin redirect that must still work, the guard on all three
    shared `http_*_json` helpers, and the three states of the new
    `plaintext_exposure` doctor check. The HTTP fixture binds a
    loopback socket *without* the reverse DNS lookup
    `http.server.HTTPServer.server_bind` performs — that lookup blocks
    for ~30 s on a host with no reachable resolver, and the suite must
    not depend on the machine's DNS.
  - 1 new in 0.4.20 — the packaging test's own declaration check runs
    in a subprocess with `tomllib` blocked at the import system level,
    because `tomllib` is stdlib only from Python 3.11 while the
    project supports 3.10. The 3.10 CI job is the only runner that
    would have caught it, so the 3.10 path is now exercised on every
    version.
  - 8 new in 0.4.19 — `tests/test_packaging_2026_11_01.py`: the wheel
    and the sdist are built for real from a *pristine* source copy
    (setuptools caches its file list in `egg-info/SOURCES.txt` and
    packages a stale `build/lib`, so building in the working tree
    would make the assertion pass for the wrong reason) and every
    non-Python file in the package tree is asserted to be inside them;
    the wheel is then unpacked and the benchmark is run out of it, the
    way a PyPI install does.
  - 37 new in 0.4.18 — `tests/test_lexical_ranking_2026_11_01.py` (21),
    `tests/test_bench_2026_11_01.py` (16): the replacement idf, the
    exact-match rule, the degenerate-scale detector, the evidence-chain
    symptom (`bm25` must not round to `0.0` for a CJK query), the
    unchanged candidate set, and the benchmark's determinism, fixture
    pinning and CLI modes.
  - 77 new in 0.4.16 — `tests/test_subject_key_2026_10_25.py` (16),
    `tests/test_latest_only_2026_10_25.py` (14),
    `tests/test_dream_2026_10_25.py` (26),
    `tests/test_dream_cli_http_2026_10_25.py` (21).
  - 3 new in 0.4.17 — the dream pass's dry-run contract
    (`tests/test_dream_2026_10_25.py`): a dry run must not rewrite the
    `memories.score` column.
  - 21 new in 0.4.4 (`tests/test_cli_rules.py` + `tests/test_short_query.py`)
  - cognitive-sleep stages / abort + bulk `get_signals` covered in
    `tests/test_universal_memory.py` (e.g. `test_get_signals_*`,
    `test_cognitive_sleep_*`) and `tests/test_serve_handlers.py`
    (`test_returns_all_six_stages_even_when_empty`).
  - prior releases (`tests/test_universal_memory.py` etc.).
- New code should ship with at least one focused unit test in `tests/`.
- CI (`.github/workflows/tests.yml`) runs ruff + mypy (advisory) + pytest
  with a 60% coverage floor.
