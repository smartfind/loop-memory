# Namespace isolation — who may read which memory, and who may write it

> **Status:** shipped in **0.4.22** (2026-11-15).
> Audit: `docs/research/2026-11-15.md`.

Loop Memory stores every memory under an optional `(agent_id, user_id)`
pair. Those two columns are the *namespace*: the row belongs to an
agent, to a user, or — when both are `NULL` — to nobody in particular,
which makes it **global**.

This page is the contract for how a namespace is applied to a read.

---

## The rule

> **The namespace predicate lives in the SQL, not in the caller.**

A caller that asks for a namespace gets a result set that was
*selected* by that namespace, not a result set that was *filtered*
after the selection. Concretely, the `LIMIT` is applied to the
scoped rows.

| Caller asks for | A row is visible when |
| --- | --- |
| nothing (no namespace) | always — legacy see-everything behaviour |
| `agent_id = "a1"` | `row.agent_id IS NULL` (global) **or** `row.agent_id = "a1"` |
| `user_id = "u1"` | `row.user_id IS NULL` (global) **or** `row.user_id = "u1"` |
| both | both predicates hold |

The SQL fragment lives in one place,
`loop_memory/storage/sqlite_store.py::_scope_clause`, and every
retrieval channel builds its query from it.

### Why "global rows stay visible"

A memory written by the ingest pipeline carries no `agent_id` — it
describes *the user's work*, not one agent's view of it. The
watcher, the consolidator and the dream job all write global rows.
Hiding them from every scoped caller would make the memory useless:
the agent would see only what it wrote itself.

This is also the semantics the SDK has always documented: *"Memories
with no `agent_id` set are treated as global and visible to every
caller."*

---

## What shipped in 0.4.22

The weekly audit for this release found that the namespace filter
**did not work**, in two different ways.

### 1. On the legacy path it was a silent no-op

`GET /api/v1/recall?agent_id=X` was documented as *"Unified recall
filtered to a single Agent namespace"*. But the filter was applied to
the store's **output**, and the legacy `MemoryStore.recall()` never
returned the `agent_id` / `user_id` columns. The route's predicate
read `None`/`None` for every row, decided every row was "global", and
let all of them through.

**An agent that explicitly asked for its own namespace was handed
every other agent's memories as well.**

### 2. On the hybrid path it ran after the `LIMIT`

`MemoryStore.recall_hybrid()` fuses three channels (BM25, semantic,
entity) and trims the result to `limit`. The filter ran afterwards,
on the trimmed list. A foreign namespace could therefore spend the
caller's *entire* result budget: an agent asking for 5 hits could get
**zero**, while its own matching rows sat further down the ranking.

### The fix

| Surface | Change |
| --- | --- |
| `storage/sqlite_store.py` | new `_scope_clause()` builder; `recall()`, `recall_hybrid()` and `recall_as_of()` take `agent_id` / `user_id` and apply the predicate **in SQL** |
| `storage/retrieval.py` | `bm25_search()` takes `agent_id` / `user_id` and applies the predicate to **both** the FTS5 query and the `LIKE` backstop |
| `search_by_embedding()` | semantic channel scoped in SQL |
| `search_memories_by_entity_names()` | entity channel scoped in SQL |
| `recall()` output | now carries `agent_id` / `user_id` on every hit, so a namespace is visible to the caller and a filter applied on top of the payload can tell the rows apart |
| `serve/routes/memories.py` | `/api/v1/recall` passes the namespace into the store instead of filtering its output |
| `serve/routes/system.py` | `/api/recall` accepts `agent_id` / `user_id` |
| `mcp/__init__.py` | the `recall` tool scopes to `LOOP_MEMORY_AGENT_ID` / `LOOP_MEMORY_USER_ID`, and accepts explicit overrides |
| `sdk.py` | a client bound to a namespace **reads** from it, not just writes into it |
| `cli/commands/read.py` | `loop-memory recall --agent-id <id> --user-id <id>` |

Every retrieval channel is scoped, so the fused ranking — and the
`limit` that trims it — only ever sees the caller's own rows.

### Behaviour change (read this one)

`MemoryClient.memory(store, agent_id="x")` and
`MemoryClient.http(url, agent_id="x")` now **read** from the `x`
namespace, not just write into it. Before 0.4.22 they wrote into
`x` and read from everywhere, which is exactly the asymmetry that
hid the leak.

If you relied on the old see-everything behaviour, pass an explicit
empty string:

```python
client.recall("deploy process", agent_id="")   # no restriction
```

For the HTTP surface, simply omit the parameter.

---

## Using it

### HTTP

```bash
# only what agent "codex" wrote (plus global memories)
curl 'http://127.0.0.1:7767/api/v1/recall?q=deploy&agent_id=codex'

# everything (legacy behaviour)
curl 'http://127.0.0.1:7767/api/v1/recall?q=deploy'
```

### SDK

```python
from loop_memory.sdk import MemoryClient

client = MemoryClient.http("http://127.0.0.1:7767", agent_id="codex")

client.remember("the deploy pipeline uses blue/green")   # written as "codex"
hits = client.recall("deploy pipeline")                   # read as "codex"

hits = client.recall("deploy pipeline", agent_id="")      # escape hatch: no restriction
```

### MCP

The MCP server is started once per client, so the environment already
identifies the caller:

```bash
LOOP_MEMORY_AGENT_ID=codex loop-memory mcp
```

The `recall` tool then answers from that namespace. The tool also
accepts explicit `agent_id` / `user_id` arguments, which override the
environment; an empty string means "no restriction" on a **read**.

On a **write** the same spelling names the global namespace, and an
**absent** argument means the session's own namespace — so
`remember`/`forget`/`feedback` all address the same thing unless the
caller says otherwise:

```jsonc
// the session's own namespace (LOOP_MEMORY_AGENT_ID)
{"text": "the deploy pipeline uses blue/green", "external_id": "deploy-1"}

// the global namespace, shared by every caller
{"text": "the deploy pipeline uses blue/green", "external_id": "deploy-1", "agent_id": ""}
```

### CLI

```bash
loop-memory recall "deploy pipeline" --agent-id codex
loop-memory recall "deploy pipeline" --user-id alice
```

---

## The one deliberate loose end

An **explicitly empty** namespace (`agent_id=""`) means "no
restriction" rather than "match nothing" on the **read** side.

This is a conscious choice. Upstream projects that added hard
tenancy this week went the other way: `plastic-labs/honcho` v3.6.0
refuses to give a tenant an empty namespace, and
`thedotmack/claude-mem` made *"an explicitly empty project selection
show nothing instead of observations from every project"* (#5866).

Loop Memory's `agent_id` is an *optional narrowing filter* on a
single-user store, not a hard multi-tenant boundary, so the escape
hatch is kept — but it is explicit, documented, and never the
default. A future strict mode (fail-closed on an empty namespace) is
the obvious next step if Loop Memory grows into a shared deployment.

Since **0.4.24** the same spelling also has a *defined* meaning on
the write side: an explicitly empty namespace names the **global**
namespace, on every surface. See [the namespace rule](#the-namespace-rule-audit-2026-11-30-loop-memory-0424)
below.

---

## What this does **not** change

`GET /api/v1/memories` (the list endpoint) keeps its **exact-match**
semantics: `agent_id=x` returns only the rows whose `agent_id` is
exactly `x`, and global rows are excluded. That endpoint has always
behaved that way and 0.4.22 leaves it alone.

Since **0.4.24** the one exception is an *empty* namespace on that
endpoint: `agent_id=` names the global namespace, so it returns the
rows whose `agent_id` is `NULL` (plus the rows an older release
stored with a literal empty string — see the namespace rule below).

Recall is deliberately more forgiving, because the global rows are
the ones the ingest pipeline writes.

---

## The write side (audit 2026-11-22, loop-memory 0.4.23)

0.4.22 made the namespace a **read** guarantee. 0.4.23 closes the
other half: a namespace is a **write** guarantee too.

### The rule

> A write touches **only** the rows of its own namespace.

The namespace of a memory is the pair `(agent_id, user_id)`, compared
with SQLite's null-safe `IS` operator:

| `agent_id` | `user_id` | namespace |
| --- | --- | --- |
| `NULL` | `NULL` | **global** — shared by every caller |
| `"codex"` | `NULL` | the `codex` agent, no user |
| `"codex"` | `"alice"` | the `codex` agent acting for `alice` |

The global namespace is a namespace like any other. An agent-scoped
write does **not** reach into it.

### What was broken

`MemoryStore.upsert_memory()` matched the namespace with

```sql
((agent_id IS ? AND user_id IS ?)              -- the caller's own rows
 OR (agent_id IS NULL AND user_id IS NULL AND ? IS NULL))  -- the global rows
```

The second branch was gated on the **user_id** parameter, so it
fired for every caller that had an agent but no user — the common
case. Two consequences, both reproduced before the fix:

1. **An agent write superseded a global row of the same slot.** The
   shared fact disappeared from every other caller's recall and was
   replaced by one agent's private value.
2. **An agent write collapsed onto a global row with the same text
   and overwrote it**, re-labelling the shared row with the agent's
   own `agent_id`. Every other caller lost the memory.

Both are now impossible: the namespace is matched *exactly*, one
`(agent_id, user_id)` pair.

### A slot has a clock (fact time, not arrival time)

A logical fact slot (`subject_key`) keeps **one** live version. The
live version used to be "whatever was written last", which meant a
fact that arrived late but happened *earlier* could take the slot
away from the current conclusion — replaying an old transcript made
the store answer with the stale value.

The slot is now ordered by **fact time**:

```
fact_time = COALESCE(valid_at, created_at)
```

* `created_at` is when the fact became true (or, when the caller did
  not say, when it was written);
* `valid_at` is when the fact starts being true, and wins over
  `created_at` when both are present.

A write whose fact time is **older** than the slot's live version
does not take the slot. It is recorded as the historical version
instead: the pointer still reads forward (old → new), the row is
never deleted, and the newer conclusion keeps answering the query.

The read side agrees: `_filter_latest_only()` picks the winner of a
slot by the same fact time, so the write path and the read path
cannot disagree about which version of a fact is current.

### The fact time has to survive the surface

`POST /api/v1/memories` used to parse `created_at`, validate it, and
then **drop it** — the row was stamped with "now". The batch route
and the SDK already honoured it, so the two surfaces of the same
operation disagreed.

| Surface | `created_at` | `subject_key` |
| --- | --- | --- |
| `POST /api/v1/memories` | honoured since 0.4.23 | since 0.4.16 |
| `POST /api/v1/memories:batch` | since 0.4.15 | since 0.4.23 |
| `MemoryClient.remember(...)` (in-process) | since 0.4.16 | since 0.4.16 |
| `MemoryClient.remember(...)` (HTTP) | since 0.4.23 | since 0.4.16 |

### `external_id` is idempotent everywhere

The unique index is `(agent_id, user_id, external_id)`, but SQLite
treats NULLs as distinct inside a unique index — so two global rows
with the same `external_id` are perfectly legal. The re-route was
also guarded by `agent_id is not None`, so a global caller never
re-routed at all and every re-push created another row.

The re-route now runs for **every** namespace, matched exactly, so
re-pushing the same `(agent_id, user_id, external_id)` updates the row
in place — in the global namespace too.

---

## The namespace rule (audit 2026-11-30, loop-memory 0.4.24)

0.4.22 made the namespace a **read** guarantee and 0.4.23 a **write**
guarantee. 0.4.24 closes the last gap: the *spelling* of a namespace
means the same thing on every surface, and the global namespace is a
first-class namespace you can address.

### The rule

> A namespace is written **absent** or **explicitly empty** — and the
> two are not the same.

| argument | meaning | where the session identity comes from |
| --- | --- | --- |
| **absent** | the surface's own session identity | the SDK's `agent_id=` default; the MCP server's `LOOP_MEMORY_AGENT_ID` / `LOOP_MEMORY_USER_ID` |
| **explicitly empty** (`""` or whitespace) | the **global** namespace | — |

The store normalises the namespace on the way in, so `None` and `""`
are the *same* namespace (a `NULL` `agent_id`), and a whitespace-only
name is normalised away too — it is not a name anybody can address,
so keeping it would create another invisible namespace.

### What was broken

The escape hatch the README documents — *"pass `agent_id=""` to write
into the global namespace"* — meant three different things:

| surface | before 0.4.24 | where the row landed |
| --- | --- | --- |
| SDK store client, SDK HTTP client, REST route | stored the literal empty string as a namespace **name** | a namespace nobody could address — a dead letter box: another agent asking for its own namespace never saw it, and the writer could not find it again by `external_id` |
| MCP `remember` | `arguments.get("agent_id") or ctx` | the **session's** private namespace — the caller asked for a shared memory and got a private one |
| every **read** path | a falsy namespace meant "no restriction" | the global namespace |

So the documented way to write a *shared* memory wrote a *private*
one on MCP, and wrote an *unreachable* one on the SDK and REST
surfaces. The only reliable way to lose a memory was to use the
escape hatch.

### The second defect — the global namespace had no address

`find_memory_by_external_id()` bailed out on a falsy `agent_id` and
then compared with `=`, and `agent_id IS NULL` is not
`agent_id = ''`. So a memory written into the global namespace could
never be found:

* `forget(external_id=...)` silently reported `deleted=0`;
* `feedback(external_id=...)` silently did nothing;
* an external system that pushed a memory could never update or
  delete its own row.

The lookup now normalises the namespace the same way the write side
does and matches it with a null-safe predicate, so `None` and `""`
both reach the global namespace.

### The old rows

Rows written **before** 0.4.24 by a caller that used the empty-string
escape hatch carry a literal `''` in `agent_id`. They were the same
namespace all along, so they stay addressable: the exact-match
predicates match `agent_id IS NULL` **or** `agent_id = ''`, and the
old escape hatch keeps working instead of leaving a second dead
letter box behind.

### One rule, every surface

| surface | absent | explicitly empty |
| --- | --- | --- |
| SDK store client | `agent_id=` / `MemoryClient.memory(store, agent_id=...)` | the global namespace |
| SDK HTTP client | the client's default `agent_id` | the global namespace |
| REST route | no session identity — the global namespace | the global namespace |
| MCP `remember` / `forget` / `feedback` | `LOOP_MEMORY_AGENT_ID` | the global namespace |

The MCP tools keep the two apart deliberately: `remember` with an
absent `agent_id` writes into the session's own namespace, and
`forget` with an absent `agent_id` reaches that same namespace — a
session does not silently delete *shared* memories it did not write.
To reach the global namespace from MCP, say so explicitly:

```json
{"external_id": "pref-dark", "agent_id": ""}
```

---

## The identity is not a content filter (audit 2026-12-15, loop-memory 0.4.26)

The namespace (`agent_id` / `user_id`) is what narrows the **memories**.
The wiki has its own visibility list (`scope`: the client tokens
`codex` / `claude` / `hermes` / `openclaw` plus `global` and `all`).
Those are two different jobs, and the MCP recall tool used to do them
with one argument:

```python
# before 0.4.26
source = arguments.get("source") or ctx_agent
```

The caller's **identity** was sent as a **content** filter. On the
hybrid recall path that narrowed the shared memory pool to one
watcher; on the legacy path it did not " + EM + " so the answer depended
on which path the deployment took. The identity belongs in the
namespace (`agent_id`, which the tool already sends), and the wiki's
visibility token is a separate argument.

The store now spells the two apart:

| argument | narrows | rule |
| --- | --- | --- |
| `source` | the **memories** | one watcher; `codex/thread-1` counts as `codex`; applied by *both* recall paths, before the limit |
| `wiki_scope` | the **wiki** | the visibility token; defaults to `source`, so every existing caller is unchanged |

The shared pool stays shared: the watchers write global rows (a NULL
`agent_id`) on purpose, so every agent benefits from what the others
learned. A caller that wants one watcher's memories asks for it
explicitly " + EM + " and both recall paths honour it the same way.

---

## Upstream pattern references

Patterns only — no code was copied.

| Project | Release | What was borrowed |
| --- | --- | --- |
| `plastic-labs/honcho` | v3.6.0 (2026-11-10, AGPL-3.0) | `tenant_id` leading every primary key; the predicate scoped **every read and write**; refusing to hand out an empty namespace |
| `EverMind-AI/EverOS` | v1.6.0 / v1.7.0 (2026-11-11) | owner-scoped deletion; `503 SESSION_BUSY` instead of a half-done delete |
| `thedotmack/claude-mem` | v15.16.x → v15.18.4 (2026-11-11 → 11-15) | "each eve scope gets its own claude-mem project by default"; per-host hook identity; bounded listing offsets |
| `vectorize-io/hindsight` | v1.2.1 (2026-11-10) | #6280 — a bank clone can no longer take over another bank's alias |
| `rohitg00/agentmemory` | v0.9.33 (2026-11-09) | "enrichment scoped to the current project" (#1220); "scoped reflection stays in its project" (#1544) |
| `TencentCloud/TencentDB-Agent-Memory` | v2.0.4 (2026-11-19) | "整理按对话发生的时间排序，后到的更早事实不再覆盖较新的结论" — order the consolidation by when the conversation happened, so a later-arriving earlier fact no longer overwrites a newer conclusion |
| `thedotmack/claude-mem` | v15.19.0 (2026-11-16) | #6105 — the MCP `save_memory` tool honours the same exclusion rule the HTTP route already honoured: one operation must enforce one rule on every surface |
| `rohitg00/agentmemory` | v0.9.34 (2026-11-28) | #1846 — "memories saved through a bridge that has its own `AGENT_ID` carry that agent": the identity the caller asked for is the identity the write carries |
| `CaviraOSS/LongMemory` | v2.0.1 (2026-11-28) | #181 — scope MCP tool calls to the authenticated tenant; #171 — project-level memory isolation |
| `thedotmack/claude-mem` | v17.1.1 (2026-11-29) | #6545 — mark the handoff *before* the request, so a refused write is not retried into a second one: the same "one operation, one row" invariant the `external_id` tuple enforces |
| `rohitg00/agentmemory` | v0.9.35 (2026-12-06) | #1872 — "The `mem::remember` duplicate check searches only memories, so observations no longer crowd real candidates out of its top 50": one search surface, one rule — otherwise the answer depends on which channel happened to fire |
| `thedotmack/claude-mem` | v17.3.2 (2026-12-02) | #6951 — "A full-history export can no longer overwrite your archive with an empty one": the backup must survive the act of taking it |

---

## See also

- `docs/api.md` — the HTTP surface
- `docs/architecture.md` — where the predicate sits in the retrieval pipeline
- `docs/research/2026-11-15.md` — the weekly audit the read-side release came from
- `docs/research/2026-11-22.md` — the weekly audit the write-side release came from
- `docs/research/2026-12-15.md` — the weekly audit the recall-contract release came from
- `docs/research/2026-11-30.md` — the weekly audit the one-rule release came from
- `docs/transport-security.md` — who may talk to the API at all (the host guard, 0.4.24)
