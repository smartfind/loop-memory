# HTTP API reference

Loop Memory exposes a FastAPI app on `127.0.0.1:7767` by default. The
interactive Swagger UI is served at **`/docs`** and the OpenAPI schema at
**`/openapi.json`** — this page is the canonical, hand-curated reference that
the UI consumes, so if you change a route, update this file in the same PR.

All routes are JSON-in / JSON-out unless noted. The default Content-Type is
`application/json`. Errors are returned as `{"detail": "..."}` with an
appropriate 4xx/5xx status.

## Conventions

- IDs are short strings (memory ids look like `m_3f9a2c1b`, session ids like
  `s_2026_07_18_…`). They are stable across the lifetime of the database.
- Timestamps are Unix epoch seconds (float).
- Scores are floats in `[0, 1]` unless otherwise noted.
- `POST` endpoints that mutate state return the updated object; `DELETE`
  returns `{"ok": true}`.
- `agent_id` / `user_id` are **absent** or **explicitly empty**, and the two
  are not the same (since 0.4.24). An **absent** namespace means the
  caller's own session namespace (the SDK's default `agent_id`, the MCP
  server's `LOOP_MEMORY_AGENT_ID`); an **explicitly empty** one — `""` or
  whitespace — means the **global** namespace, on every surface. A memory
  written into the global namespace can be addressed by `external_id` like
  any other. See [`docs/namespace-isolation.md`](namespace-isolation.md).
- The **public** routes (the ones that need no bearer token) never carry
  an absolute path: the home directory becomes `~` and the per-user
  temporary root becomes `<tmp>` (audit 2026-12-15, loop-memory 0.4.27).
  The same applies to the server's access log, where the query
  parameter **names** are kept and the values are dropped.
- Every read route clamps its `limit` (1..500) and reports the limit
  that was actually applied as `applied_limit`, so a short answer can
  be told from a truncated one.

## Read surface

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/` | Serves the Vue 3 single-page UI |
| GET | `/api/stats` | Aggregate counters (memories, sessions, wiki pages). The `path` field is **redacted**: the home directory becomes `~`, so the account name and the home layout do not leave the machine (audit 2026-12-15, loop-memory 0.4.27) |
| GET | `/api/insights` | Insights-dashboard payload (charts, decay distribution) |
| GET | `/api/weekly-report` | Auto-generated weekly digest |
| GET | `/api/source-health` | Per-source watcher status |
| GET | `/api/diag` | Diagnostic snapshot for bug reports. The `db_path`, the `cli_path` and the client config paths in the `clients` block are **redacted** the same way (audit 2026-12-15, loop-memory 0.4.27) |
| GET | `/api/install-hooks` | The detected clients and their MCP / hook state (read-only, public). The config paths are redacted like everywhere else |
| GET | `/api/pipeline` | Pipeline state per stage (scanned/dropped/wiki counts) |
| GET | `/api/pipeline/{stage}/items` | Items currently sitting in a given stage |
| GET | `/api/pipeline/score-distribution` | Histogram of memory scores |
| GET | `/api/pipeline/decay-stats` | Decay curve + per-bucket counts |
| GET | `/api/memories/{mid}/score` | Score breakdown for a single memory |
| GET | `/api/memories/{mid}/stats` | Per-memory lifetime stats (since 0.4.7): `recall_count`, `positive`, `negative`, `last_recalled_at`, `last_feedback_at`, `age_seconds`, `superseded_by`, `text` (truncated at 240 chars). 404 if the memory id is unknown. |
| GET | `/api/signals` | Active scoring signals (recall / feedback / negative) |
| GET | `/api/graph` | Knowledge-graph nodes + edges (used by the 3D view) |
| GET | `/api/graph/entity/{name}/memories` | Memories backing a graph entity |
| GET | `/api/sessions` | All conversation sessions, paginated |
| GET | `/api/sessions/counts` | Session counts grouped by source |
| GET | `/api/sessions/{session_id}/memories` | Memories of one session |
| GET | `/api/memories` | List memories. Query params: `source?`, `session_id?`, `kind?`, `min_score?`, `since?`, `until?`, `q?` (substring of the text), `limit` (1—500, clamped) and `offset` (rows to skip **after** the filters, applied by the database). Every filter is a parameter of the store query, so the limit counts the rows that survived them — since 0.4.26 the `source` and `session_id` filters used to run in Python *after* the store's `LIMIT`, and a store whose newest rows came from another watcher answered `?source=codex` with **no rows at all**. `offset` has been documented here since 0.3.0 but was silently ignored until 0.4.26, so a client paging with it got the first page forever; an unbounded `limit=-1` became SQLite's `LIMIT -1` (*no limit*) and dumped the whole store. |
| GET | `/api/memories/page` | Cursor-paginated memory list (since 0.3.0, audit O11). Query params: `limit` (1–500, clamped), `before_id`, `after_id`, `session_id?`, `source?`, `kind?`, `min_score?`. Response: `{rows[], next_before_id, next_after_id, count}`. The cursor is a **memory id** and the boundary is the composite key `(created_at, id)` — since 0.4.25 the walk visits **every** row exactly once, including rows that share a `created_at` (which is caller-settable, so a whole batch can carry one timestamp; before 0.4.25 the rows of such a tie group that fell after the page boundary were reachable through **no** page). `before_id` returns the rows strictly older than the boundary, `after_id` the rows strictly newer; an unknown cursor is a `404`. |
| GET | `/api/recall` | Top-K recall for a query (`?q=…&k=10`). Each memory hit carries a `why: [...]` provenance list naming the scoring signals that contributed (`keyword_match`, `tag_match`, `high_importance`, `high_score_field`, `high_recall_count`, `short_query_boost`) since 0.4.6. Superseded memories are filtered out; the chain is queryable via `/api/v1/cognitive/audit/supersede`. Since 0.4.9 the `as_of` query param enables bi-temporal recall (loomcycle v1.33+): a float epoch or ISO-8601 string that answers "what did we know about this query at that moment?". When set, the response carries `mode: "as_of"` so a caller can tell apart legacy/hybrid/as_of. Since 0.4.16 the `latest_only=1` query param collapses the answer to **one row per logical fact** (Mem0 v2 `SearchMemoryOptions.latest_only` parity): rows outside their validity window at *now* are dropped, a `subject_key` slot resolves to its newest live row, and near-duplicate texts collapse to the newest one. Since 0.4.25 the near-duplicate fold compares **claims**, not just prose: rows whose comparison operators or numeric literals differ (`retries > 0` vs `retries < 0`, `> 0` vs `> 5`) are never folded together, so opposite facts stay in the answer. The response echoes `latest_only: true/false`. The `limit` is clamped to 1—500 like every other read route and the limit that was actually applied comes back as `applied_limit`, so a caller can tell a short answer from a truncated one (audit 2026-12-15, loop-memory 0.4.27). Since 0.4.26 `source` narrows the **memories** to one watcher (both recall paths apply the same rule: `codex/thread-1` counts as `codex`), while the wiki's **visibility** token — the client tokens `codex` / `claude` / `hermes` / `openclaw` plus `global` and `all` — is a separate argument (`wiki_scope`, which defaults to `source`). Before 0.4.26 the legacy and the hybrid path read `source` differently, so the same agent got a different answer depending on how it asked. Since 0.4.22 the `agent_id` / `user_id` query params restrict the answer to one namespace; the predicate is applied **inside** the store's SQL, so the `limit` counts only the caller's own rows, and a memory with no `agent_id` stays global and visible to everyone. |
| GET | `/api/recall/outline` | L0 outline recall (since 0.4.8, tigerless-labs/agent-memory v0.3.0 recall-ladder pattern). Same ranked lists as `/api/recall` but each hit carries only `id` + `kind` + `abstract` (≤ 80 chars) + `score` + `why` — never the full body. Use this when an agent needs to *decide* which candidate to open; fetch the body via `/api/memories/{id}` once committed. `bump` defaults to 0 so the L0 listing does not inflate `recall_count`. |
| GET | `/api/llm-audit` | Recent LLM calls + token usage |
| GET | `/api/write-guard` | Write-guard rail status |
| GET | `/api/wiki` | List wiki pages |
| GET | `/api/wiki/{page_id}` | Single wiki page (full body, evidence, tags) |
| POST | `/api/export/okf` | OKF v0.2 bundle export (since 0.4.9, Google OKF v0.2 spec + akitaonrails/ai-memory 2.0 + okf-memory/okf-agent-memory). The files are written through an unpredictable temporary file and moved into place, so a symlink planted at one of the bundle's names is **replaced** instead of followed, and an interrupted export leaves the previous file (audit 2026-12-21, loop-memory 0.4.28). Body: `{ "out_dir": "...", "scope": "global" | "<source>"? }`. Writes one `.md` file per wiki page under `<out_dir>/pages/<slug>.md` plus an `index.md` index, with YAML frontmatter on every page so an OKF-aware tool can ingest the bundle without re-parsing the body. Returns `{ out_dir, pages, page_count, index_path, okf_version, scope_filter }`. |
| POST | `/api/import/okf` | OKF v0.2 bundle import (since 0.4.12, thecolourfoundation/rune + okf-memory/okf-agent-memory Issues #12-#15 + Deja-Vu + Google OKF v0.2 spec). Body: `{ "in_dir": "...", "scope": "global" | "<source>"?, "dry_run": false?, "skip_conflicts": false? }`. Walks `<in_dir>/index.md` + `<in_dir>/pages/*.md` and upserts each page as a wiki row keyed on `(scope, slug)`. `in_dir` is validated by `_safe_resolve_path` (live DB + system dirs are still refused). Returns `{ in_dir, imported, updated, skipped, errors: [{path, reason}], okf_version, scope, dry_run }`. |
| GET | `/api/wiki/export` | Bulk export (`?format=markdown|json`) |
| GET | `/api/wiki/{page_id}/export` | Single-page export with context |
| GET | `/api/admin/llm/providers` | Registered provider specs |
| GET | `/api/admin/llm/config` | Saved LLM config (no secrets) |
| GET | `/api/admin/llm/status` | Live status: `api_key_set`, `last_test_ok`, `reachability`, … |
| GET | `/api/admin/llm/runs` | Recent distillation runs |

## Write surface

| Method | Path | Body | Purpose |
| --- | --- | --- | --- |
| POST | `/api/admin/ingest` | `{items:[…]}` | Bulk-ingest raw conversations (used by the watcher) |
| POST | `/api/admin/evolution/run` | `{dry_run?:bool, full?:bool}` | Trigger the 5-stage distillation now |
| POST | `/api/admin/rescore` | `{}` | Re-score every memory using the current model |
| POST | `/api/admin/gc` | `{older_than_days:int}` | Garbage-collect low-importance memories |
| POST | `/api/admin/consolidate` | `{}` | Legacy single-pass consolidator |
| POST | `/api/admin/consolidate-now` | `{}` | Same as above, force-run synchronously |
| POST | `/api/admin/bump-recall` | `{memory_id, delta?}` | Increase the recall counter on a memory (used by hooks) |
| POST | `/api/admin/graph/rebuild` | `{}` | Rebuild the knowledge graph from scratch |
| POST | `/api/memories/{mid}/feedback` | `{kind:"up"|"down", note?}` | User feedback signal |
| POST | `/api/contradictions/resolve` | `{a,b, action:"merge"|"keep_both"|"discard_a"|"discard_b"}` | Resolve a detected contradiction |
| PUT | `/api/admin/llm/config` | `{provider, model, behaviour?, schedule?}` | Save LLM config |
| POST | `/api/admin/llm/test` | `{provider, model?, api_key?}` | Connectivity test |
| POST | `/api/admin/llm/run` | `{mode?:"once"|"stage1"\|…}` | Trigger an ad-hoc run |
| POST | `/api/admin/llm/schedule` | `{mode, interval_minutes?, hour?, minute?, weekday?, after_ingest_idle_sec?}` | Update scheduler |
| DELETE | `/api/admin/llm/key` | — | Forget the saved key |
| POST | `/api/wiki` | `{slug,title,summary,body,tags,importance}` | Create a wiki page |
| PUT | `/api/wiki/{page_id}` | same | Update a wiki page |
| DELETE | `/api/wiki/{page_id}` | — | Delete a wiki page |
| POST | `/api/wiki/{page_id}/resummarize` | `{hint?}` | Ask the LLM to re-summarize a single page |
| POST | `/api/wiki/import` | `{format:"json"\|"markdown", pages?\|markdown?}` | Bulk import |
| POST | `/api/wiki/ask` | `{question, k?}` | Ask a question grounded in wiki content |
| DELETE | `/api/memories/{mid}` | — | Hard-delete a memory |
| DELETE | `/api/sessions/{sid}` | — | Hard-delete a session + its memories |

## Common response shapes

```jsonc
// /api/admin/llm/status
{
  "is_running": false,
  "next_run": 1721320800.0,
  "schedule": { "enabled": true, "mode": "daily", "hour": 3, "minute": 0 },
  "behaviour": {
    "batch_size": 50, "max_text_chars": 4000, "max_output_tokens": 4096,
    "temperature": 0.3, "enable_score": true, "enable_filter": true,
    "enable_summarize": true
  },
  "provider": "MiniMax",
  "model": "MiniMax-M2.7",
  "api_key_set": true,
  "api_key_fingerprint": "ChYM·da7ff5",
  "last_test_ok": true,
  "last_test_at": 1721319000.0,
  "progress": { "stage": "cluster", "pct": 0.42, "msg": "…" }
}

// /api/recall?q=…&k=10
{
  "query": "user prefers dark mode",
  "hits": [
    { "memory_id": "m_…", "score": 0.91, "snippet": "…", "wiki_page_id": null }
  ]
}
```

### Universal Agent Memory — `/api/v1/memories`

Small, stable surface for any Agent (Codex, Claude, Hermes, OpenClaw,
or a custom bot) to remember, recall, feedback, and forget without
the legacy transcript-pipeline paths. See `docs/agent-memory-api.md`
for the full design; the route table is:

| Method | Path | Body / Query | Purpose |
| --- | --- | --- | --- |
| POST   | `/api/v1/memories`           | `{text, kind?, importance?, tags?, source?, session_id?, external_id?, agent_id?, user_id?, ttl?, subject_key?, created_at?}` | Idempotent remember. `subject_key` (since 0.4.16) names the logical slot the fact occupies — re-pushing the same slot supersedes the previous version instead of creating a parallel row. `created_at` (since 0.4.23) is the epoch at which the fact became true; it is what the slot ordering is judged on, so replaying an old transcript keeps its place in the history. The value is the epoch in **seconds**; a caller that passes milliseconds (the `Date.now()` reflex) is normalised at the write boundary since 0.4.28, because a millisecond timestamp used to sort to the front of every ordering and win the `latest_only` fold even when it was older in reality. Since 0.4.23 a write only ever touches rows of **its own namespace** — an agent-scoped write can no longer supersede or overwrite a global row — and a slot keeps the version with the greatest **fact time** (`COALESCE(valid_at, created_at)`), so a fact that arrives late but happened earlier no longer replaces the newer conclusion. See `docs/namespace-isolation.md`. |
| POST   | `/api/v1/memories:batch`     | `{items: [...]}` (≤ 500) | Bulk remember with per-item error. Each item takes the same body as the single-item route, including `created_at` and — since 0.4.23 — `subject_key`. |
| GET    | `/api/v1/memories`           | `agent_id?, user_id?, session_id?, kind?, external_id?, min_score?, q?, limit?` | List with filters |
| GET    | `/api/v1/recall`             | `q, limit?, include?, source?, agent_id?, user_id?, mode?, latest_only?` | Hybrid recall, optionally scoped to a single Agent namespace. Since 0.4.22 the namespace predicate lives in the store's SQL rather than on top of its output — see `docs/namespace-isolation.md`. A memory with a `NULL` `agent_id` / `user_id` is global and stays visible; a blank parameter means "no restriction". `latest_only=1` collapses the answer to **one row per logical fact** — and since 0.4.25 the near-duplicate fold compares claims, so rows whose comparison operators or numeric literals differ (`retries > 0` vs `retries < 0`) are never folded together. Since 0.4.26 `source` narrows the memories to one watcher on **every** recall path . The `limit` is clamped to 1—500 and the applied limit is reported as `applied_limit` (0.4.27) |
| POST   | `/api/v1/memories/{id}/feedback` | `{value, reason?}` | 👍/👎 by id |
| POST   | `/api/v1/memories/feedback`  | `{value, external_id, agent_id?, user_id?, reason?}` | 👍/👎 by external triple |
| DELETE | `/api/v1/memories`           | `?external_id=&agent_id=&user_id=` | Forget by external triple |
| DELETE | `/api/v1/memories/{id}`      | — | Forget by id |
| POST   | `/api/v1/graph/edges`        | `{src, dst, kind?, weight?, evidence_id?}` | Add a semantic edge |
| GET    | `/api/v1/graph/subgraph`     | `?q=…&max_nodes?&max_edges?` | Retrieve a grounded subgraph |
| POST   | `/api/v1/graph/rebuild`      | `{}` | Rebuild entity mentions and graph links |
| POST   | `/api/v1/cognitive/sleep`    | `{apply?, stale_days?, min_score?, …, deadline_seconds?, record_audit?}` | Suggest or apply cognitive cleanup. The response carries per-stage timings (`stages`), an `aborted` flag, and an `abort_reason` that names the stage the budget fired in (since 0.4.3). |
| POST   | `/api/v1/dream`              | `{apply?, half_life_days?, ttl_days?, utility_threshold?, similarity?, limit?, record_audit?}` | Run the sleep-time consolidation pass (since 0.4.16). **Dry run by default** — `"apply": true` is what writes; a dry run changes no memory data (it only appends a `cognitive_audit` row with `action="suggest"` per proposed action). Never deletes: stale low-utility rows are **soft-expired** (`invalid_at` stamped) and near-duplicates are merged into a supersession chain. Since 0.4.25 the merge compares **claims**, so rows that state opposite conditions (`retries > 0` vs `retries < 0`) are never merged — before, one of them was silently superseded. Response: `{actions[], considered, rescored, expired, kept, superseded, applied, elapsed_ms, stages}`. |
| GET    | `/api/v1/cognitive/audit`    | `?kind=&action=&limit=` | Read cleanup decisions |
| POST   | `/api/v1/cognitive/audit/revert` | `{id}` | Mark an audit decision reverted |
| GET    | `/api/v1/cognitive/audit/supersede` | `?target=&by=&limit=` | Walk / list the memory supersession chain (since 0.4.6, Mem0 v2.0.19 Dream pattern). `target=<id>` returns the chain walking `superseded_by`; `by=<id>` returns all losers pointing at that winner; bare list returns every superseded memory. |
| POST   | `/api/v1/export`             | `{out_dir, agent_id?, user_id?, scope?, min_importance?}` | Write a portable memory bundle |
| POST   | `/api/v1/import`             | `{in_dir, agent_id?, user_id?, dry_run?}` | Import a memory bundle |
| POST   | `/api/v1/fork`               | `{branch_tag?}` | Snapshot Wiki pages into a branch |
| POST   | `/api/snapshot`               | `{out_path}` | Write a portable SQLite snapshot of the live store (since 0.4.7, codexa-memory v0.2.0 pattern). Returns the summary dict from `loop_memory.storage.snapshot.snapshot`. Since 0.4.26 the destination is replaced **atomically**: the snapshot is built next to it and moved into place with `os.replace()`, so an archive that is already there survives a failed replacement. Before 0.4.26 the destination was unlinked first and the new file copied in, so a copy that failed half way left the user with no backup at all. |
| POST   | `/api/snapshot/restore`       | `{in_path}` | Re-hydrate a portable SQLite snapshot into the live store (since 0.4.7). Returns 400 on wrong-magic / no-magic files (a file that is not a SQLite database at all counts as no-magic since 0.4.26), 404 on missing files; never clobbers the destination store's own `schema_meta` / `llm_audit` / `auth_tokens` / `write_guard_drops` rows. |
| GET    | `/api/agents`                  | — | List all registered agents (since 0.4.8, Mem0 CLI `init --agent` pattern). Each entry: `name`, `scope`, `created_at`, `last_seen_at`, `hooks_installed`. Sorted by `last_seen_at DESC`. |
| POST   | `/api/init/agent`              | `{name, scope?, install_hooks?}` | Register (or refresh) a named agent (since 0.4.8). Idempotent — re-registering bumps `last_seen_at`. `install_hooks=true` runs the equivalent of `loop-memory install-hooks` (best-effort). |
| GET    | `/api/v1/wiki/versions`      | `?page_id=&branch_tag=&limit=` | Read Wiki version history |

The graph, cognitive, export/import, fork, SDK, CLI, and MCP details are
documented in [`docs/universal-agent-memory.md`](universal-agent-memory.md).

## The host guard (0.4.24)

`loop-memory serve` binds to `127.0.0.1`, which used to read as "only
this machine can reach it". A remote website can reach it anyway: point
an attacker-owned domain at `127.0.0.1` (**DNS rebinding**) and the
browser sends

```
Host: evil.example.com:7767
Origin: http://evil.example.com:7767
```

which the CSRF guard read as a same-origin request. The read leg was the
damaging one — the CSRF guard only ran on state-changing methods and
`GET /api/memories` is a *public* path, so a rebound `GET` exfiltrated
the whole store even with an auth token configured.

Since 0.4.24 a middleware answers a request **only** when its `Host`
header names this machine:

* `localhost` and `*.localhost`;
* the loopback and unspecified addresses (`127.0.0.1`, `::1`, `0.0.0.0`, `::`);
* this machine's own names — the hostname, the short name, the FQDN and
  every address `getaddrinfo()` reports for them;
* any name the operator added to `loop_memory_allowed_hosts`.

Anything else — in particular **any public domain name** — is refused
with `403` and a `{"error": "Host not allowed", "detail": …}` body
*before* it reaches a route, a static asset or the CSRF guard. The
refusal carries the same security headers as a normal response.

A request that arrives under an unknown **single-label** name (no dot)
is accepted from a non-browser client — a command-line tool may
legitimately use a short name — and refused from a browser (one that
carries `Sec-Fetch-*`).

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/admin/allowed-hosts` | Show the extra allowed names plus the names this machine answers to on its own |
| PUT | `/api/admin/allowed-hosts` | Replace the extra allowed names. Body: `{"allowed_hosts": ["mem.example.com"]}` — ports are stripped, names are lower-cased. An empty list restores the default (this machine only). |
| DELETE | `/api/admin/allowed-hosts` | Restore the default: only the names this machine owns |

Add an entry only for a **reverse proxy that forwards its own domain** —
the proxy then has to send the original `Host`, or the request is
refused. `loop-memory doctor` gained a `host_guard` check that reports
the active allow-list.

---

## Versioning & stability

- The `/api/*` namespace is considered stable for the `0.x` series. Breaking
  changes bump the path to `/api/v2/…` and ship with a deprecation alias.
- The non-`/api/` top-level route (`/`, `/docs`, `/openapi.json`) is the UI
  surface and may move at any time.

## Programmatic clients

- The MCP server (`loop_memory/mcp/`) implements a small subset of the above
  routes as MCP tools — see `docs/auto-capture.md` for how to wire it into
  Claude/Codex.
- The CLI (`loop-memory`) is a thin wrapper around the same routes — useful
  for cron jobs and shell pipelines.

### Authenticating a remote client (0.4.21)

Every route except the public ones (`/api/healthz`, `/api/readyz`, the
static assets, `/`, `/docs`) needs `Authorization: Bearer <token>` once a
token exists. The SDK sends it for you:

```python
from loop_memory.sdk import MemoryClient

client = MemoryClient.http(
    "https://memory.example.com",
    token="lm-…",            # -> Authorization: Bearer lm-…
)
client.remember("deploys go out on Tuesdays")
```

**Transport rules.** The SDK refuses to send memory data — or the token —
over a plaintext connection to a non-loopback host, and refuses a URL
that embeds credentials. Plain `http://` to `127.0.0.1` / `localhost` /
`::1` is still allowed (the traffic never leaves the host). Redirects
that downgrade `https://` → `http://`, and cross-origin redirects that
would replay the `Authorization` header, are refused as well.

The full contract, including the `allow_insecure=True` /
`LOOP_MEMORY_ALLOW_INSECURE=1` opt-in for private tunnels, is in
[docs/transport-security.md](./transport-security.md). The host guard —
which decides *who may reach the API at all* — is in
[SECURITY.md](../SECURITY.md) and in `docs/api.md` above.
