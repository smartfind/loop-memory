## [0.4.28] - 2026-12-21

### fix

- **A fact keeps its sign.** The claim signature — the key that decides
  whether two rows state the same fact — reads the comparison
  operators and the numbers out of a text, and the numbers were read
  *without their sign*:

  ```python
  # before 0.4.28
  _NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
  ```

  So "the retry budget is -1 when the queue is empty" and "the retry
  budget is 1 when the queue is empty" had the **same** signature
  (`num:1`), the near-duplicate fold kept only the newer one, and the
  agent was told the opposite value — with nothing to notice. The
  recall tokenizer drops the sign (it has no notion of punctuation),
  so the signature has to carry it.

  The same hole swallowed the **dashes of a long option**: "--verbose"
  and "verbose" tokenised alike and were folded as one fact.

  The signature now keeps everything the tokenizer throws away:

  | helper | what it carries |
  | --- | --- |
  | `comparison_operators(text)` | `>=` `<=` `!=` `=` `<` `>` (since 0.4.25) |
  | `numeric_literals(text)` | the numbers **with their sign** (since 0.4.28) |
  | `long_options(text)` | the long options — `--verbose` is not `verbose` (since 0.4.28) |

  A sign counts only when it is attached to the digits and not
  preceded by a word character, so "version-2" contributes the number
  2 and "a - 1" contributes 1. The 0.4.25 rules (the comparison
  operators, the plain near-duplicate fold) are unchanged.

  Upstream pattern reference (no code copied):
  `thedotmack/claude-mem` v17.19.0 (2026-12-21) -- #7685 ("Notes
  that differ only by a minus sign or a long option, such as `-1` and
  `1`, are no longer merged").

- **One unit, whatever the caller passes.** The timestamps a *caller*
  sets are taken at face value, so a caller that passed milliseconds
  — the JavaScript `Date.now()` reflex — stored a row a thousand times
  too far in the future. Nothing warned about it, because a
  millisecond timestamp is a perfectly valid float. The row simply:

  * sorted to the **front** of every ordering (the cursor walk, the
    list, the "newest" queries);
  * **won** the `latest_only` fold even when it was older in reality,
    so the answer to "what is the retry budget?" was the opposite
    value; and
  * lived a thousand times longer than its TTL asked for.

  The unit is normalised **once**, at the write boundary
  (`loop_memory/storage/epochs.py`): a value that cannot be epoch
  seconds is divided down until it can be — at most three steps, so
  milliseconds, microseconds and nanoseconds all become seconds, and a
  seconds timestamp is left exactly as it was. The threshold is
  `1e11`, which is the year 5138 in seconds and 1973 in milliseconds,
  so a far-future date in seconds is untouched.

  Upstream pattern references (no code copied):
  `thedotmack/claude-mem` v17.20.0 (2026-12-21) -- #7728, #7731,
  #7765, #7766, #7783, #7791 ("Records saved in seconds and records
  saved in milliseconds are compared as the same moment").

- **A bundle is not written through someone else's link.** Both
  exporters wrote their files with `open(path, "w")`, and `open()`
  **follows a symlink**. The bundle is written at predictable names
  (`MEMORY.md`, `index.md`, `pages/<slug>.md`), so a symlink planted
  at one of them received the content and the export wrote wherever
  the link pointed. Reproduced before the fix: a link at `MEMORY.md`
  pointing at an unrelated file received the whole bundle.

  `loop_memory/storage/atomic_write.py` writes through an
  **unpredictable temporary file** in the same directory and then
  `os.replace()`s it into place: `os.replace` **replaces** the
  destination path (a symlink there is removed, not followed), the
  file appears whole or not at all, and the temporary name is created
  with `O_EXCL` (a link planted at *that* name cannot be followed
  either) and with mode `0666`, so the process umask still decides
  the permissions exactly as a plain write would.

  Upstream pattern reference (no code copied):
  `thedotmack/claude-mem` v17.20.3 (2026-12-23) -- #7958 ("written
  through an unpredictable temp file, so a planted symlink is not
  followed").

- **A page does not sort the whole table.** The recall orders by
  `(score, importance, created_at)` and the LIKE backstop by
  `(importance, created_at)`. With only single-column indexes SQLite
  had no index to answer either order, so **every** recall sorted
  **every matching row** into a temporary B-tree — on disk, for every
  call:

  ```
  SCAN m
  USE TEMP B-TREE FOR ORDER BY
  ```

  Four composite indexes (`idx_mem_rank`, `idx_mem_imp_rank`,
  `idx_wiki_rank`, `idx_entities_rank`) answer the four orders
  directly, so the recall walks the index and stops at the limit. On
  the live store the common query went from 2.7 ms to 0.2 ms and the
  hybrid recall from 9.2 ms to 8.0 ms; the point is not the
  milliseconds today but the **disk spill**, which grows with the
  store.

  The plans of the *other* hot queries (the list, the cursor, the slot
  lookup, the signal and mention joins) were checked against the new
  indexes and are unchanged.

  Upstream pattern references (no code copied):
  `thedotmack/claude-mem` v17.20.3 (2026-12-23) -- #7944, #7947 ("Two
  queries that ran on every context refresh no longer spill sort data
  to disk. One user measured about 900 GB of writes a day").

### feature

- **`loop_memory/storage/epochs.py`** — the shared epoch unit rule
  (`normalise_epoch()`), used by every write that takes a
  caller-supplied timestamp.
- **`loop_memory/storage/atomic_write.py`** — the shared
  symlink-safe writer (`atomic_writer()`, `write_text_atomic()`), used
  by both exporters.

### test

- 26 new regression cases in
  `tests/test_claims_epochs_and_exports_2026_12_27.py`. **13 of them
  fail against 0.4.27**, so they pin the defects rather than the
  implementation. They cover: the claim signature (the sign, the long
  option, a hyphenated word that is not a negative number), the fold
  end to end (opposite signed numbers stay apart, the 0.4.25 operator
  rule and the plain paraphrase fold still behave), the export
  symlinks (both exporters, the page files, the atomic replacement, no
  leftover temporary file), the epoch unit (seconds, milliseconds,
  microseconds, nanoseconds, the fold and the cursor order, the
  session timestamps) and the recall plans (no temp B-tree, the rank
  indexes). Suite at **1283 passed / 4 skipped**.

### doc

- `docs/research/2026-12-27.md` -- the weekly audit this release came
  from: 477 releases across 14 of the 31 watched repositories, the
  release bodies read in full, and the adopt / defer / reject
  decisions (including why the secret redaction, the write receipt and
  the queue-status fix were deferred).
- `docs/api.md` -- the `created_at` parameter states that the value is
  epoch **seconds** and that a millisecond value is normalised; the
  OKF export row states the symlink-safe write.
- `docs/architecture.md` -- a new *a fact keeps its sign, a timestamp
  keeps its unit* section: the claim signature, the epoch unit, the
  atomic writer and the recall indexes.

## [0.4.27] - 2026-12-21

### fix

- **The public routes carry no account name.** Loop Memory's read-only
  routes are **public** — no bearer token is needed — and three of them
  answered with absolute paths:

  | route | what it returned |
  | --- | --- |
  | `GET /api/stats` | `path` = `/Users/<name>/.loop_memory/loop_memory.db` |
  | `GET /api/diag` | `db_path` (the same) and `cli_path` (the executable) |
  | `GET /api/diag` | the client-discovery block: every client's config path and OpenClaw's watch paths |
  | `GET /api/install-hooks` | the same client-discovery block |

  An absolute path carries the account name and the layout of the home
  directory. The dashboard *redacted* it client-side — with a
  macOS-only regex, so a Linux path was never redacted at all — and the
  tooltip carried the full path anyway.

  The redaction moved to the server, in one shared place
  (`loop_memory/security/redaction.py`): the home directory becomes
  `~`, and the per-user temporary root becomes `<tmp>` (on macOS the
  temp path carries a uid-derived hash, which identifies the account
  just as the home directory does). A path outside the home directory
  carries no account name and is left alone.

  Upstream pattern references (no code copied):
  `thedotmack/claude-mem` v17.11.0 (2026-12-16) — #7269 ("`GET
  /api/stats` no longer returns the database file path, which exposed
  your username and home folder layout"); `topoteretes/cognee` v1.6.15
  (2026-12-16) — SDK-2152 ("Leave repo paths and URLs off on the local
  server").

- **The log carries no query.** `loop-memory serve` ran uvicorn with
  its default access log, and uvicorn records the whole request line —
  query string included:

  ```
  INFO:     127.0.0.1:57624 - "GET /api/recall?q=my%20private%20password
  for%20the%20bank HTTP/1.1" 200 OK
  ```

  So every question the user asked the store — and every substring they
  searched their own memories for — was written to a plain file in
  `/tmp` in cleartext.

  A redacting access formatter is now installed through uvicorn's own
  `log_config`, so the access log keeps working exactly as before — it
  just stops writing the user's words to disk. The parameter **names**
  are kept (a request log that says nothing about the request is hard
  to read) and the values are dropped:

  ```
  INFO:     127.0.0.1:57624 - "GET /api/recall?q=<redacted>&limit=<redacted>
  HTTP/1.1" 200 OK
  ```

  Upstream pattern reference (no code copied):
  `vectorize-io/hindsight` v1.3.3 (2026-12-18) — #7497 ("recall and
  reflect no longer log the user's query or answer at INFO").

- **The store opens on an old SQLite.** The FTS5 search mirror is
  built with the `trigram` tokenizer, which arrived in SQLite 3.34
  (2020-12-01). Older builds do not have it — macOS 10.15 ships
  SQLite 3.28, macOS 11 ships 3.32, Debian 10 ships 3.31 — and

  ```sql
  CREATE VIRTUAL TABLE memories_fts USING fts5(..., tokenize = 'trigram');
  ```

  fails there with *no such tokenizer*. The schema runs before anything
  else, so the store could not be **created**, let alone opened, and
  the error that surfaced was the raw sqlite3 message.

  The tokenizer is now chosen at run time:

  ```python
  def fts5_tokenizer() -> str:
      if sqlite3.sqlite_version_info >= (3, 34, 0):
          return "trigram"
      return "unicode61"
  ```

  On an older build the store falls back to word matching instead of
  substring matching (the LIKE backstop still covers short CJK
  queries) and everything else keeps working. The `SCHEMA` constant
  stays a valid, directly executable DDL — the substitution happens on
  the way into the database — and the one-shot migration compares
  against the *expected* tokenizer, so a fallback build does not
  rebuild the mirror on every open.

  Upstream pattern reference (no code copied):
  `thedotmack/claude-mem` v17.5.0 (2026-12-14) — #7219 ("one database
  update used SQL that the SQLite built into macOS 12 (3.37) doesn't
  understand").

- **A read route says what it applied.** The two recall routes had no
  bound on `limit`, while every other read route was clamped (1..500
  since 0.4.26). A caller asking for 100,000 rows got whatever
  matched, with nothing in the answer to say that the request had been
  cut short. Both routes now clamp the limit to 1..500 and report the
  limit that was actually applied as `applied_limit`, so a short answer
  can be told from a truncated one. The MCP tool's own clamp (50) is
  unchanged.

  Upstream pattern reference (no code copied):
  `rohitg00/agentmemory` v0.9.38 (2026-12-18) — #1937 ("Request more
  than 100 recall results and the response reports `applied_limit:
  100`").

### feature

- **`loop-memory doctor` gained a `search_tokenizer` check** (the
  thirteenth). It reports the FTS5 tokenizer the search mirror uses
  and warns when the mirror is not the one this SQLite build expects
  — so the 0.4.27 fallback is visible instead of silent.
- **`loop_memory/security/redaction.py`** — the shared redaction
  helpers: `redact_home()`, `redact_path()` and `redact_query()`.
- **`GET /api/recall` and `GET /api/v1/recall` report `applied_limit`**,
  the limit that was actually used.

### test

- 28 new regression cases in
  `tests/test_redaction_and_sqlite_compat_2026_12_21.py`. **13 of them
  fail against 0.4.26**, so they pin the defects rather than the
  implementation. They cover: the redaction helpers, the public routes
  (the stats path, the diag paths, the client config paths, and a
  sweep of *every* public route for the home directory), the
  access-log formatter (the parameter names kept, the values dropped),
  the recall limit (bounded, and the applied limit reported), the
  SQLite fallback (the store opens on a simulated 3.32, the mirror is
  not rebuilt on every open, the fallback is recorded) and the
  doctor's `search_tokenizer` check. Suite at **1257 passed / 4
  skipped**.

### doc

- `docs/research/2026-12-21.md` — the weekly audit this release came
  from: 883 releases across 16 of the 31 watched repositories, the
  release bodies read in full, and the adopt / defer / reject
  decisions.
- `docs/api.md` — the conventions now state that the public routes
  carry no absolute path and that the access log carries no query
  value; the `/api/stats`, `/api/diag`, `/api/install-hooks`,
  `/api/recall` and `/api/v1/recall` rows state the redaction, the
  bound and the applied limit.
- `docs/architecture.md` — a new *what leaves the machine is less than
  what entered it* section: the redaction, the log, the SQLite
  fallback and the recall bound.

## [0.4.26] - 2026-12-15

### fix

- **The read filter belongs in the query, not on top of the answer.**
  `GET /api/memories?source=codex` asked the store for the newest
  `limit * 4` rows of **any** source, dropped the ones that did not
  match in Python, and truncated the rest to `limit`:

  ```python
  # before 0.4.26
  rows = store.list_memories(..., limit=limit * 4)   # newest of ANY source
  rows = [r for r in rows if (r.source == source)]   # filter in Python
  rows = rows[:limit]
  ```

  A store whose newest rows came from another watcher therefore
  answered the request with **no rows at all** while hundreds of
  matching rows sat further down -- the caller read "there is nothing
  here" and stopped paging. Reproduced before the fix: 1000 `claude`
  rows written after 50 `codex` rows, and `?source=codex&limit=10`
  returned **0 rows** against a store that held 50. The `session_id`
  filter was worse on the same branch: it was left out of the query
  entirely and re-applied on top afterwards, so the page was truncated
  twice.

  Both filters are parameters of the store query now, so the limit
  counts the rows that survived them -- the same lesson as the
  namespace predicate (audit 2026-11-15, loop-memory 0.4.22).

  Upstream pattern reference (no code copied):
  `NevaMind-AI/memU` v3.0.0-beta.0 (2026-12-09) -- #580 ("paginate
  list_all_recall_files with a keyset cursor"), #663 ("validate
  RecallFile pagination inputs").

- **A documented page parameter that does nothing is a broken
  promise.** `offset` has been on `GET /api/memories` in the API
  reference since 0.3.0 -- and **no code read it**. A client paging
  with `?limit=5&offset=5` got the first page again, forever
  (FastAPI ignores unknown query parameters, so the call looked like
  it worked).

  The same route had no bound on `limit` at all: `limit=-1` became
  SQLite's `LIMIT -1`, which means *no limit*, and dumped the whole
  store in one response. The sibling routes (`/api/v1/memories`,
  `/api/memories/page`) already clamped to 1..500; the dashboard's own
  route and the two session routes did not.

  `offset` is applied by the database now (`LIMIT ? OFFSET ?` in
  `MemoryStore.list_memories()`), so it counts the rows that survived
  the filters, and `limit` is clamped to 1..500 on the three routes
  that read rows without a bound. The dashboard's own calls (`limit:
  200` / `300` / `500`) are inside the new bound.

  Upstream pattern reference (no code copied):
  `CaviraOSS/LongMemory` V2.1.3 (2026-12-10) -- #247 ("bound
  longmemory_recall when k is omitted").

- **A failed replacement must not destroy the previous archive.** The
  snapshot writer built the new file under the **system** temp
  directory, **unlinked the destination**, and only then moved the new
  file into place:

  ```python
  # before 0.4.26
  if out.exists():
      out.unlink()                # the old archive is gone
  shutil.move(str(tmp), str(out))  # a cross-device move is a *copy*
  ```

  A cross-device move -- the normal case when `TMPDIR` is on another
  filesystem, the usual setup on a Linux server -- is a **copy**,
  not a rename, and the destination had already been deleted by then.
  A copy that failed half way (no space, a permissions change, a
  dropped mount) left the user with **no backup at all** and a
  truncated file in its place. On a single filesystem the `unlink` +
  `rename` pair threw away the atomicity the rename alone would have
  given.

  The snapshot is built in a temp directory **next to the
  destination** and moved into place with `os.replace()`: one
  filesystem, one atomic rename, and the archive that is already there
  survives every failure up to the final instant. The restore side
  learned one thing too -- a file that is not a SQLite database at
  all ("file is not a database" is a `DatabaseError`, not an
  `OperationalError`) now raises the same friendly `ValueError` as a
  file with the wrong magic, instead of a raw sqlite3 exception.

  Upstream pattern reference (no code copied):
  `thedotmack/claude-mem` v17.3.2 (2026-12-02) -- #6951 ("A
  full-history export can no longer overwrite your archive with an
  empty one"); `rohitg00/agentmemory` v0.9.36 (2026-12-13) -- #1968
  ("Backups preserve observation and lesson access logs, including
  after an interrupted restore").

- **One surface, one rule: the two recall paths must agree.**
  Loop Memory has two recall paths -- the legacy `recall()` and the
  RRF-fused `recall_hybrid()` -- and they answered the same question
  *differently*:

  | path | `source="codex"` | used by |
  | --- | --- | --- |
  | `recall()` | every watcher's memories | the **MCP server** |
  | `recall_hybrid()` | only the `codex` memories | the HTTP surface, the SDK, the CLI |

  So the same agent got a different answer depending on how it asked,
  and the "one source" contract was true on one surface and false on
  the other.

  The MCP tool made it worse: it sent the caller's **identity** as
  the `source` argument (`source = arguments.get("source") or
  ctx_agent`). An identity is not a content filter -- on the hybrid
  path it narrowed the shared memory pool to one watcher, on the
  legacy path it did not, so the answer depended on which path the
  deployment took.

  The two jobs are now two arguments:

  * `source` -- restrict the **memories** to one watcher. Both paths
    apply it, with the same rule (`codex/thread-1` counts as
    `codex`), before the limit, so the limit counts the rows that
    survived it. The rule lives in one place
    (`retrieval.source_matches()`), so the two paths cannot drift
    apart again.
  * `wiki_scope` -- the wiki's **visibility** token (the client
    tokens `codex` / `claude` / `hermes` / `openclaw` plus `global`
    and `all`; see `loop_memory/wiki/scope.py`). It defaults to
    `source`, so every existing caller is unchanged.

  The MCP tool now sends the identity as the **namespace** (which is
  what it is -- `agent_id` was already doing that job) and keeps the
  wiki scoped to the client. The shared memory pool stays shared: the
  watchers write global rows on purpose, so every agent benefits from
  what the others learned, and the namespace (`agent_id` /
  `user_id`) is what narrows them. An explicit `source` argument still
  works and is now in the tool's schema.

  Upstream pattern reference (no code copied):
  `rohitg00/agentmemory` v0.9.35 (2026-12-06) -- #1872 ("The
  `mem::remember` duplicate check searches only memories, so
  observations no longer crowd real candidates out of its top 50").

### feature

- **`loop_memory/storage/retrieval.py` gained the shared source
  rules** -- `source_token()` and `source_matches()` -- so the wiki
  scope filter and the memory source filter cannot drift apart.
- **`MemoryStore.list_memories()` gained an `offset`** and the
  ordering is total (`created_at`, `id`), matching the cursor walk
  of 0.4.25.
- **The MCP `recall` tool declares its `source` argument** in the
  input schema, so an agent can ask for one watcher's memories.

### test

- 37 new regression cases in
  `tests/test_read_filters_and_snapshot_2026_12_15.py` (27) and
  `tests/test_recall_channels_2026_12_15.py` (10). **23 of them fail
  against 0.4.25**, so they pin the defects rather than the
  implementation. They cover: the source filter on a page of
  competing sources, the session filter on the same branch, the
  documented `offset` (applied, counting the filtered rows, past the
  end, negative), the limit clamp (the maximum, a negative limit that
  used to mean *no limit*, the default page), the store's own
  `offset`, the session routes' limit, the snapshot's atomic
  replacement (a failed replacement keeps the old archive and leaves
  no partial file, no temp directory behind, a valid and restorable
  file, a nested destination), the foreign-file refusal, and the
  recall contract (the two paths agree, the legacy path honours the
  source, a sub-source counts as its parent, the wiki scope is its
  own argument, the MCP tool keeps the shared pool and honours an
  explicit source). Suite at **1229 passed / 4 skipped**.

### doc

- `docs/research/2026-12-15.md` -- the weekly audit this release came
  from: 1171 releases across 17 of the 31 watched repositories (633
  of them new since 2026-12-07), the release bodies read in full, and
  the adopt / defer / reject decisions.
- `docs/api.md` -- `GET /api/memories` is documented with its real
  filter, offset and limit contract; the recall rows state that
  `source` narrows the memories and `wiki_scope` names the wiki's
  visibility token.
- `docs/architecture.md` -- a new *the filter is in the query* section:
  the read filters, the paging contract, the atomic snapshot and the
  two recall paths.

## [0.4.25] - 2026-12-07

### fix

- **The cursor walk reaches every row.** `MemoryStore.list_memories_cursor()`
  — the engine behind `GET /api/memories/page` — compared the boundary
  row's `created_at` alone and ordered by `created_at` alone:

  ```sql
  -- before 0.4.25
  WHERE created_at < ?          -- before_id
  ORDER BY created_at DESC LIMIT ?
  ```

  `created_at` is **caller-settable** (`remember(created_at=...)` on the
  SDK, `POST /api/v1/memories` on the REST surface), so a whole batch of
  rows can share one timestamp. With a single-column cursor the page
  boundary landed *inside* such a tie group, and the rows of that group
  that sort after the boundary were returned by **no page at all** — a
  walk over ten tied rows returned **three** of them and the other
  **seven** were unreachable through any sequence of pages. Reproduced
  before the fix, through the public endpoint as well.

  The boundary is now the **composite key** `(created_at, id)`:

  ```sql
  -- after 0.4.25
  WHERE created_at < ? OR (created_at = ? AND id < ?)
  ORDER BY created_at DESC, id DESC LIMIT ?
  ```

  `id` is the primary key, so the order is **total**: every row has
  exactly one position and "strictly before the boundary" agrees with
  the ordering by construction. A walk now visits every row exactly
  once — with ties, with unique timestamps, and with rows inserted
  between pages. A new `idx_mem_created_id` index serves the query
  without sorting the tie group at query time. The wire contract is
  unchanged: the cursor is still a memory id (`before_id` /
  `after_id` / `next_before_id` / `next_after_id`).

  Upstream pattern reference (no code copied):
  `plastic-labs/honcho` v3.8.0 (2026-12-04) — #1619: "A walk that
  follows it does not skip or repeat rows while the list changes,
  which an offset walk does without the cache (2.6 % of rows skipped
  in a 47,500-row walk with concurrent writes)."

- **Opposite facts no longer fold into one row.** The near-duplicate
  stage — rule 3 of `latest_only` recall, and the write-side stage of
  the dream pass — decided that two rows said the same thing by
  comparing them with the **recall tokenizer**. That tokenizer is
  tuned for matching a short query against a long document: it drops
  every token shorter than two characters and has no notion of
  punctuation. So

  ```
  "retries > 0 means the request failed"
  "retries < 0 means the request failed"
  ```

  both tokenised to `{retries, means, the, request, failed}` —
  Jaccard **1.0** — and the fold kept the newer row. An agent asking
  "when do retries happen?" was answered with a fact about a
  condition that never holds, with no error anywhere. The dream pass
  went further: it marked the losing row **superseded**, so the fact
  was not just missing from the answer, it was gone from the store's
  current view.

  The inversion is the tell: the old fold merged the *opposite*
  claims and kept the *paraphrases* apart ("...on every request" vs
  "...on every request again" scored 0.83 and stayed two rows).

  Identity now has its own vocabulary, in a new module
  `loop_memory/storage/identity.py`:

  | helper | what it produces |
  | --- | --- |
  | `comparison_operators(text)` | `>=` `<=` `!=` `=` `<` `>` as standalone tokens (`==` folds onto `=`, `<>` onto `!=`) |
  | `numeric_literals(text)` | every numeric literal, normalised (`5` = `5.0`, `007` = `7`) |
  | `claim_signature(text)` | the two together — the **veto key** |
  | `identity_tokens(text, base_tokens)` | the caller's tokens **plus** the comparison operators |

  Two rows may only be folded into one fact when their **claim
  signatures are equal**. A different operator (`>` vs `<`) or a
  different number (`0` vs `5`) means the rows make different claims,
  and no amount of prose similarity can fold them together. The veto
  is applied on the read side (`recall` / `recall_hybrid` with
  `latest_only=1`) and on the write side (the dream pass).

  Numbers are in the signature as well as operators: upstream fixed
  the operator case, but the same root cause drops every single-digit
  number from the recall tokenizer, so `"retries > 0 ..."` and
  `"retries > 5 ..."` were still one fact.

  The recall tokenizer itself is deliberately untouched: it serves
  LIKE / BM25 matching, where dropping short tokens and punctuation
  helps, and changing it would move every lexical-ranking baseline
  (audit 2026-11-01, loop-memory 0.4.18). Identity gets its own
  vocabulary instead of borrowing the recall one.

  Upstream pattern reference (no code copied):
  `thedotmack/claude-mem` v17.2.3 (2026-12-04) — #6747: "**Dedup
  keeps observations about opposite conditions apart** — titles such
  as `retries > 0` and `retries < 0` were merged into one row.
  **Standalone comparison operators are now part of the title's
  identity**."

### feature

- **`loop_memory/storage/identity.py`** — the shared identity
  vocabulary described above: `comparison_operators()`,
  `numeric_literals()`, `claim_signature()` and `identity_tokens()`.
  One module, used by the read side and the write side, so the two
  cannot disagree about what "the same fact" means.

### test

- 24 new regression cases in
  `tests/test_pagination_and_identity_2026_12_07.py`. **12 of them
  fail against 0.4.24**, so they pin the defects rather than the
  implementation. They cover: the cursor walk over tied timestamps
  (descending and ascending), a page size that splits a tie group,
  mixed tie / unique timestamps, rows inserted between pages, the
  strict cursor boundary, the unknown cursor, the single-row store,
  and the HTTP endpoint; plus the claim identity — opposite
  comparison operators (`>` vs `<`), `!=` vs `=`, different numbers,
  the hybrid path, `latest_only` agreeing with the full recall, the
  plain near-duplicate fold still folding, the distinct-fact case
  still not folding, the default recall unchanged, the dream pass no
  longer superseding an opposite claim, the dream pass still
  superseding a real near-duplicate, and the identity helpers
  themselves. Suite at **1192 passed / 4 skipped**.

### doc

- `docs/research/2026-12-07.md` — the weekly audit this release came
  from: 537 releases across 11 of the 31 watched repositories, the
  release bodies read in full, and the adopt / defer / reject
  decisions (including why the batch-transaction and unknown-flag
  upstream fixes were rejected).
- `docs/architecture.md` — a new *every row reachable, every fact
  distinct* section: the composite cursor key and why a
  single-column cursor skips rows, the identity vocabulary and why it
  is separate from the recall tokenizer.
- `docs/api.md` — `GET /api/memories/page` is now documented (it was
  implemented since 0.4.12 but never listed), including the composite
  cursor semantics; `latest_only=1` and `POST /api/v1/dream` now
  state that the near-duplicate fold compares claims.

## [0.4.24] - 2026-11-30

### fix

- **The API answers only for a host this machine owns.** `loop-memory
  serve` binds to `127.0.0.1`, which used to read as "only this
  machine can reach it". A remote website can reach it anyway: point
  an attacker-owned domain at `127.0.0.1` (**DNS rebinding**) and the
  browser sends

  ```
  Host: evil.example.com:7767
  Origin: http://evil.example.com:7767
  ```

  Loop Memory's CSRF guard compared `Origin` with `Host`. Both come
  from the client, so the guard read the request as same-origin and
  let it through. The **read** leg was the damaging one: the CSRF
  guard only ever ran on state-changing methods, and
  `GET /api/memories` is a *public* path — so a rebound `GET`
  exfiltrated the whole store **even with a bearer token
  configured**. Reproduced before the fix (`curl -H "Host:
  evil.example.com" -H "Origin: http://evil.example.com"` → **200**;
  `GET /api/memories` → **200** with the memory text).

  A host guard now answers a request only when its `Host` header
  names this machine — `localhost` / `*.localhost`, the loopback and
  unspecified addresses, the host's own names (hostname, short name,
  FQDN and the addresses `getaddrinfo()` reports for them), or a name
  the operator added explicitly. Anything else, in particular **any
  public domain name**, is refused with `403` and a security header
  *before* it reaches a route, a static asset or the CSRF check. The
  security headers were extracted into a shared helper at the same
  time, because the 401 / 403 early-exit paths used to answer
  without them.

  Upstream pattern reference (no code copied):
  `EverMind-AI/EverOS` v1.8.0 (2026-11-25) — "Every route now
  refuses a request that carries another site's `Origin` **or arrives
  under a public domain name**".

- **One namespace rule on every surface.** The escape hatch the README
  documents — *"pass `agent_id=""` to write into the global
  namespace"* — meant three different things:

  | surface | before 0.4.24 | where the row landed |
  | --- | --- | --- |
  | SDK store client, SDK HTTP client, REST route | stored the literal empty string as a namespace **name** | a namespace nobody could address — a dead letter box: another agent asking for its own namespace never saw it, and the writer could not find it again by `external_id` |
  | MCP `remember` | `arguments.get("agent_id") or ctx` | the **session's** private namespace — the caller asked for a shared memory and got a private one |
  | every **read** path | a falsy namespace meant "no restriction" | the global namespace |

  So the documented way to write a *shared* memory wrote a *private*
  one on MCP, and an *unreachable* one on the SDK and REST surfaces.
  The rule is now identical everywhere:

  * the argument is **absent** → the surface's own session identity
    (the SDK's `agent_id=` default, the MCP server's
    `LOOP_MEMORY_AGENT_ID` / `LOOP_MEMORY_USER_ID`);
  * the argument is **explicitly empty** (`""` or whitespace) → the
    **global** namespace;
  * the store normalises the namespace on the way in, so `None` and
    `""` are the same namespace and no invisible namespace can be
    created.

  Upstream pattern reference (no code copied):
  `rohitg00/agentmemory` v0.9.34 (2026-11-28) — "On a shared server,
  memories saved through a bridge that has its own `AGENT_ID` **carry
  that agent**": the identity the caller asked for is the identity
  the write carries.

- **The global namespace is addressable by `external_id` too.**
  `find_memory_by_external_id()` bailed out on a falsy `agent_id` and
  then compared with `=`, and `agent_id IS NULL` is not
  `agent_id = ''`. A memory written into the global namespace could
  therefore never be found: `forget(external_id=...)` silently
  reported `deleted=0`, `feedback(external_id=...)` silently did
  nothing, and an external system that pushed a memory could never
  update or delete its own row. The lookup now normalises the
  namespace the same way the write side does and matches it with a
  null-safe predicate. The rows an older release stored with a literal
  empty string stay addressable too — they were the same namespace
  all along, and leaving them behind would have created a second dead
  letter box.

### feature

- **`GET` / `PUT` / `DELETE /api/admin/allowed-hosts`** manage the
  extra host names the operator allows (for a reverse proxy that
  forwards its own domain). `GET` also reports the names this
  machine answers to on its own. Names are compared without their
  port and case-insensitively.
- **`loop-memory doctor` gained a `host_guard` check** (the twelfth
  check). It reports the active allow-list and the machine's own
  names.

### test

- 60 new regression cases in `tests/test_dns_rebinding_2026_11_30.py`
  (33) and `tests/test_namespace_surfaces_2026_11_30.py` (27), plus 2
  new cases for the `host_guard` doctor check. **16 of the namespace
  cases fail against 0.4.23** and **7 of the host-guard cases fail
  against the unpatched `serve/app.py`**, so they pin the defects
  rather than the implementation. They cover: the `Host` header in
  all three shapes, the guard policy per host class, browser-fetch
  detection, the rebind against the real routes (read *and* write
  leg, with and without an auth token), the namespace rule on all
  four write surfaces, the absence-vs-empty distinction on the MCP
  tools, and the `external_id` addressing of a global row through the
  SDK (in-process and HTTP), the REST routes and MCP. Suite at
  **1168 passed / 4 skipped**.

### doc

- `docs/api.md` — a new *host guard* section with the policy table
  and the three `allowed-hosts` routes; the conventions now state
  that an absent and an explicitly empty namespace are not the same.
- `docs/namespace-isolation.md` — a new *namespace rule* section: the
  rule, the per-surface table of what was broken, the `external_id`
  addressing of the global namespace, the old rows, and the
  absent-vs-empty matrix.
- `docs/architecture.md` — the host-guard middleware and its position
  in the request lifecycle, and the namespace normalisation.
- `SECURITY.md` — a new *DNS rebinding* section with the attack, the
  fix and the residual risk.
- `docs/research/2026-11-30.md` — the weekly audit this release came
  from: 93 releases across 15 of the 32 watched repositories, the
  release bodies read in full, and the adopt / defer / reject
  decisions.

## [0.4.23] - 2026-11-22

### fix

- **A write can no longer leave its namespace.** The weekly audit for
  this release (2026-11-22) read the same upstream theme the
  ecosystem converged on — *a slot has an identity, and it has a
  clock* — against Loop Memory's own **write** path, and found that
  the namespace guarantee of 0.4.22 stopped at the store's read
  side. `MemoryStore.upsert_memory()` matched the namespace with

  ```sql
  ((agent_id IS :agent AND user_id IS :user)
   OR (agent_id IS NULL AND user_id IS NULL AND :user IS NULL))
  ```

  The second branch was gated on the **user_id** parameter, so it
  fired for every caller that had an agent but no user — the common
  case. Two consequences, both reproduced before the fix:

  * **An agent-scoped write superseded a *global* row of the same
    logical slot.** The shared fact silently disappeared from every
    other caller's recall and was replaced by one agent's private
    value.
  * **An agent-scoped write collapsed onto a *global* row with the
    same text and overwrote it**, re-labelling the shared row with
    the agent's own `agent_id` — so every other caller lost the
    memory entirely.

  The namespace is now matched **exactly**, one `(agent_id, user_id)`
  pair, with SQLite's null-safe `IS` operator. The global namespace
  `(NULL, NULL)` is a namespace like any other: it matches itself
  and nothing else. The predicate now covers all three write paths —
  the `external_id` re-route, the content-hash dedup and the
  subject-key supersession. See `docs/namespace-isolation.md`.

- **A logical fact slot is ordered by *fact time*, not by arrival
  time.** Supersession used to be "whatever was written last wins",
  so a fact that arrived late but happened *earlier* — replaying an
  old transcript, a backfill, a re-run of the consolidator — took the
  slot away from the current conclusion and the store answered with
  the stale value. The slot now keeps the version with the greatest

  ```
  fact_time = COALESCE(valid_at, created_at)
  ```

  A write whose fact time is **older** than the slot's live version
  no longer takes the slot: it is recorded as the historical version
  (the pointer still reads forward, old → new, and no row is ever
  deleted), and the newer conclusion keeps answering the query.
  `_filter_latest_only()` picks the winner of a slot by the same key,
  so the read side and the write side cannot disagree about which
  version of a fact is current.

  Upstream pattern reference (no code copied):
  `TencentCloud/TencentDB-Agent-Memory` v2.0.4 (2026-11-19) —
  "整理按对话发生的时间排序，后到的更早事实不再覆盖较新的结论"
  (organise by when the conversation happened; a later-arriving
  earlier fact no longer overwrites a newer conclusion).

- **`POST /api/v1/memories` stores the `created_at` it already
  validated.** The route parsed `created_at`, rejected a non-numeric
  value with a `400`, and then **dropped it** — the row was stamped
  with "now". That is what made a fact's *fact time*
  indistinguishable from its *arrival time*, and it is what let a
  stale replay win a logical slot. The batch route and the SDK
  already honoured it, so the two surfaces of the same operation
  disagreed; they agree now. Upstream pattern reference (no code
  copied): `thedotmack/claude-mem` v15.19.0 (#6105) — the MCP
  `save_memory` tool honours the same exclusion rule the HTTP route
  already honoured, because *one operation must enforce one rule on
  every surface*.

- **A global `external_id` re-push updates the row in place.** The
  re-route was guarded by `agent_id is not None`, so a caller with no
  agent never re-routed and every re-push of the same `external_id`
  created another row. The unique index `(agent_id, user_id,
  external_id)` cannot catch it either: SQLite treats NULLs as
  distinct inside a unique index, so two global rows carrying the
  same `external_id` are perfectly legal. The re-route now runs for
  every namespace, matched exactly.

### feature

- **`POST /api/v1/memories:batch` accepts `subject_key`.** A logical
  fact slot could only be written one row at a time, which made it
  unusable for exactly the "many facts, one answer each" workloads
  it exists for. Each batch item now takes the same body as the
  single-item route.

### test

- 22 new regression cases in
  `tests/test_fact_slots_2026_11_22.py`; **9 of them fail against
  0.4.22**, so they pin the defects rather than the implementation.
  They cover: the namespace of a write (global vs agent vs user, and
  the same-namespace regression), `external_id` idempotency in every
  namespace, fact-time ordering (a late-arriving older fact, a newer
  fact arriving later, `valid_at` winning over `created_at`, the
  supersession chain still answering `recall_as_of`), and the fact
  time surviving the single-item route, the batch route and both SDK
  backends. Suite at **1106 passed / 4 skipped**.

### doc

- `docs/namespace-isolation.md` — a new *write side* section: the
  namespace rule, what the old predicate did, the fact-time rule,
  the per-surface support matrix for `created_at` / `subject_key`,
  and the `external_id` guarantee.
- `docs/architecture.md` — the subject-key write path now shows the
  fact-time ordered, namespace-exact SQL, plus a new section on
  namespace isolation in the write path.
- `docs/api.md` — `POST /api/v1/memories` documents `created_at` and
  the write-side guarantees; the batch route documents `subject_key`.
- `SECURITY.md` — a new *namespace isolation on writes* row and the
  matching prose.
- `docs/research/2026-11-22.md` — the weekly audit this release came
  from: 113 releases across 16 of the 32 watched repositories, the
  release bodies read in full, and the adopt / defer / reject
  decisions.

## [0.4.22] - 2026-11-15

### feature

- **The agent-namespace filter now works — and it is enforced in the
  query instead of on top of the answer.** The weekly audit for this
  release (2026-11-15) turned up a real hole rather than a
  hypothetical one. `GET /api/v1/recall?agent_id=X` was documented as
  *"Unified recall filtered to a single Agent namespace"*, but the
  filter was applied to the store's **output**, and it had two
  separate failure modes:

  * **On the legacy path it was a silent no-op.** The legacy
    `MemoryStore.recall()` never returned the `agent_id` / `user_id`
    columns, so the route's predicate read `None`/`None` for every
    row, decided every row was "global", and let all of them
    through. **An agent that explicitly asked for its own namespace
    was handed every other agent's memories as well.**
  * **On the hybrid path it ran after the `LIMIT`.** The filter
    worked, but it ran on the store's already-trimmed result set, so
    a foreign namespace could spend the caller's *entire* result
    budget: an agent asking for 5 hits could get **zero**, while its
    own matching rows sat further down the ranking.

  Both failures have the same root cause: **the predicate was in the
  caller instead of in the query.** That is exactly what the
  upstream projects in this window converged on:

  * `plastic-labs/honcho` v3.6.0 (2026-11-10, AGPL-3.0) made
    `tenant_id` lead every primary key, with Postgres row-level
    security scoping **every read and write**, and refused to hand a
    tenant an empty namespace;
  * `EverMind-AI/EverOS` v1.6.0 (2026-11-11) made deletion
    owner-scoped, and answered `503 SESSION_BUSY` rather than
    deleting half of a session;
  * `thedotmack/claude-mem` (v15.16.x, 2026-11-11) gave each scope
    its own project by default, and made *"an explicitly empty
    project selection show nothing instead of observations from every
    project"* (#5866);
  * `vectorize-io/hindsight` v1.2.1 stopped a bank clone from taking
    over another bank's alias (#6280).

  Those are pattern references only — no code was copied, and the two
  AGPL-3.0 projects contributed nothing but an idea.

  What shipped:

  * **A single predicate builder.**
    `loop_memory.storage.sqlite_store._scope_clause()` produces the
    SQL fragment, and every retrieval channel builds its query from
    it. The semantics are the ones the SDK has always documented: a
    row with a `NULL` `agent_id` / `user_id` is **global** and stays
    visible to everyone (the ingest pipeline, the consolidator and
    the dream job all write global rows), while a row that names a
    namespace is visible only inside it.
  * **The predicate is in the SQL of every channel.** `recall()`,
    `recall_hybrid()` and `recall_as_of()` take `agent_id` /
    `user_id`. The BM25 channel (`bm25_search`) scopes both the
    FTS5 query and the `LIKE` backstop; the semantic channel
    (`search_by_embedding`) and the entity channel
    (`search_memories_by_entity_names`) scope their own SQL. The
    fused ranking — and the `limit` that trims it — therefore only
    ever sees the caller's own rows.
  * **Every hit now reports its namespace.** `recall()` returns
    `agent_id` / `user_id` on each row, which is what makes the
    legacy no-op above impossible to reintroduce silently.
  * **All four public surfaces expose it.** `GET /api/v1/recall`
    and `GET /api/recall` accept `agent_id` / `user_id`; the MCP
    `recall` tool scopes to `LOOP_MEMORY_AGENT_ID` /
    `LOOP_MEMORY_USER_ID` (the MCP server is started once per
    client, so the environment already identifies the caller) and
    accepts explicit overrides; `loop-memory recall` gained
    `--agent-id` / `--user-id`.
  * **A client that writes into a namespace now reads from it.**
    `MemoryClient.memory(store, agent_id="x")` and
    `MemoryClient.http(url, agent_id="x")` fall back to that identity
    on `recall()`. Before this release they wrote into `x` and read
    from everywhere — the asymmetry that hid the leak. Pass
    `agent_id=""` for the explicit escape hatch.

  See `docs/namespace-isolation.md` for the full contract.

### test

- **43 new regression cases** pinning every rule above: the
    `_scope_clause()` fragment builder (empty means "not specified",
    never "match nothing"), the legacy and hybrid recall paths
    excluding a foreign namespace, global rows staying visible,
    `user_id` scoping, the `recall_as_of()` path, the budget case
    that the pre-0.4.22 code got wrong (12 foreign rows that rank
    above the caller's own row must not push it out of the answer),
    each retrieval channel scoped on its own (BM25, semantic,
    entity), the HTTP surface in both `hybrid` and `legacy` modes,
    the dashboard route, the MCP tool (environment default, explicit
    override, empty-string escape hatch), the SDK clients, and the
    CLI flags.

  Suite at **1084 passed / 4 skipped** (was 1041 / 4).

### doc

- New `docs/namespace-isolation.md` — the full contract: the rule,
    the global-row semantics, what changed on each surface, the
    behaviour change for bound SDK clients, and the one deliberate
    loose end (an explicitly empty namespace means "no restriction"
    here, where `honcho` and `claude-mem` fail closed — Loop Memory's
    `agent_id` is an optional narrowing filter on a single-user
    store, not a hard multi-tenant boundary).
- New `docs/research/2026-11-15.md` — the weekly ecosystem survey
    (94 releases in the window across 14 of the 36 watched
    repositories), with an `adopt` / `defer` / `reject` decision for
    every item.

## [0.4.21] - 2026-11-08

### feature

- **The remote SDK can finally authenticate, and it refuses to send
  memory data over a plaintext connection.** The audit for this
  release (2026-11-08) turned up a real hole rather than a
  hypothetical one. `MemoryClient.http(base_url=...)` had **no
  transport guard at all**: point it at `http://mem.example.com` and
  it opened a plain socket and shipped the user's memory text across
  the network. Worse, the HTTP backend had **no way to send the
  bearer token** — `sqlite_store.py` even carried the comment
  "header when `MemoryClient.http(..., token=...)` is given" for a
  parameter that did not exist — so the only way for a remote client
  to talk to a token-protected `loop-memory serve` was to turn auth
  *off*. That is exactly the configuration in which both the memory
  text and the token cross the network in cleartext.

  Two upstream projects closed the same hole in the same week:
  `rohitg00/agentmemory` v0.9.32 (2026-11-04, Apache-2.0) made
  "hooks send nothing to a remote plain `http://` server; use HTTPS
  for a remote server" a **breaking change**, and
  `topoteretes/cognee` v1.6.7 (2026-11-06, Apache-2.0) refuses
  "server file paths over HTTP" by default. Both are pattern
  references only — no code was copied.

  What shipped:

  * **New `loop_memory.security.transport`** — a client-side guard
    that classifies a base URL and refuses the unsafe combinations.
    Plaintext `http://` to a **non-loopback** host is refused;
    plaintext to a **loopback** address stays allowed, because that
    traffic never leaves the host and it is the default deployment
    (`http://127.0.0.1:7767`). A URL with embedded credentials is
    refused (it leaks into logs and error messages), and an
    unsupported scheme is refused. The rule is about the
    *destination*, not the scheme: a private tunnel or a VPN'd LAN is
    a legitimate deployment, so `allow_insecure=True` exists — but it
    is never silent, it warns on every construction.
  * **Bearer token support.** `MemoryClient.http(base_url, token=...)`
    and the shared `http_get_json` / `http_post_json` /
    `http_delete_json` helpers now send `Authorization: Bearer
    <token>`. The token is never interpolated into a URL and never
    appears in an error message.
  * **Redirect hardening.** The new opener refuses a `https://` →
    `http://` downgrade — urllib's stock handler follows it happily,
    which would undo the TLS guarantee one hop away from the server —
    and refuses a cross-origin redirect while a bearer token is
    attached, because urllib replays the `Authorization` header onto
    the redirect request.
  * **The server half of the story.** `loop-memory serve` records its
    bind address in the store, and a new `loop-memory doctor` check
    (`plaintext_exposure`) reports a non-loopback bind as a warning:
    the API is reachable from the network over plaintext `http://`,
    so every memory payload — and the bearer token that protects
    them — crosses the wire in cleartext.

  See `docs/transport-security.md` for the full contract.

### test

- **35 new regression cases** pinning every rule above:
  the `classify_url` / `is_loopback_host` matrix (including
  `0.0.0.0` as a *wildcard bind*, not a loopback address), the
  refusal of a plaintext remote host, the opt-in warning, the
  embedded-credential refusal, the `Authorization` header on the
  wire against a real loopback server, the token never leaking into
  an error message, both redirect refusals plus the same-origin
  redirect that must still work, the guard on all three shared
  `http_*_json` helpers, and the three states of the new doctor
  check (ok / warn / info). The two doctor tests that pinned the
  check count were updated from 10 to 11.

  The HTTP fixture binds a loopback socket **without** the reverse
  DNS lookup `http.server.HTTPServer.server_bind` performs — that
  lookup blocks for ~30 s on a host with no reachable resolver, and
  the suite must not depend on the machine's DNS.

  Suite at **1041 passed / 4 skipped** (was 1004 / 4).

## [0.4.20] - 2026-11-01

### test

- **The packaging test no longer needs `tomllib`, so the Python 3.10 CI
  job is green again.** The 0.4.19 packaging test parsed
  `pyproject.toml` with `tomllib`, which is stdlib only from Python
  **3.11** onwards, while `pyproject.toml` declares
  `requires-python = ">=3.10"`. The 3.10 job failed with
  `ModuleNotFoundError: No module named 'tomllib'`; 3.11 and 3.12
  passed, which is exactly the shape of a bug that only shows up in
  the oldest supported interpreter.

  The check now reads the `[tool.setuptools.package-data]` table
  directly — it is a flat mapping of package name to a list of glob
  strings, small enough that a TOML dependency would cost more than
  it saves. A new case runs the check in a subprocess with `tomllib`
  blocked at the import system level, so the 3.10 path is exercised
  on every version rather than only on the 3.10 runner.

  No behaviour change: the 0.4.19 distribution is unchanged and
  correct.

## [0.4.19] - 2026-11-01

### fix

- **The wheel now ships the whole dashboard and the benchmark
  fixture.** The 0.4.18 wheel contained exactly two data files:
  `loop_memory/py.typed` and `loop_memory/serve/static/index.html`.
  Every CSS, JavaScript, i18n and image asset — and the benchmark
  fixture — were **missing from the distribution**, because the
  package-data declaration was

  ```toml
  [tool.setuptools.package-data]
  loop_memory = ["py.typed", "serve/static/*.html"]
  ```

  `serve/static/*.html` is not recursive: it matches `index.html` and
  nothing else, and `loop_memory/bench/fixtures` was not declared at
  all. Two user-visible consequences, both reproduced against the
  published 0.4.18 wheel:

  - `pip install loop-memory` gave a **blank dashboard**. The server
    started fine and `GET /` returned `200`, but every asset the page
    needs 404'd: `GET /static/js/main.js` → `404`,
    `GET /static/css/app.css` → `404`. The entire Vue application,
    both stylesheets, the `en.json` / `zh.json` translation payloads
    and the logo SVGs were absent, so the page rendered as an empty
    shell. The i18n injection in `GET /` degraded gracefully (it
    already had a fallback), which is exactly why the breakage was
    silent.
  - `loop-memory bench` **crashed** with `FileNotFoundError` on the
    packaged fixture, so the benchmark that 0.4.18 introduced could
    only be run from a source checkout.

  The declaration is now per package, with recursive globs, so a new
  asset is picked up without anyone remembering to extend it:

  ```toml
  [tool.setuptools.package-data]
  loop_memory = ["py.typed"]
  "loop_memory.serve.static" = ["**/*.html", "**/*.css", "**/*.js", "**/*.json", "**/*.svg"]
  "loop_memory.bench" = ["fixtures/*.json"]
  ```

  The 0.4.19 wheel contains all 32 non-Python files in the package
  tree, and the dashboard assets and the fixture are verified to be
  present by the new packaging tests.

- **`loop-memory bench` no longer dies with a bare traceback** when
  the fixture cannot be found. It now prints what it looked for and
  what to do about it, and exits `2`.

### test

- **A packaging regression test that builds the real distribution.**
  `tests/test_packaging_2026_11_01.py` copies the build inputs into a
  pristine directory — *not* the working tree, because setuptools
  caches the file list in `loop_memory.egg-info/SOURCES.txt` and
  packages a stale copy of `build/lib`, which would make the test
  pass for the wrong reason — then builds a wheel and an sdist with
  setuptools' own PEP 517 backend and asserts that **every**
  non-Python file in the package tree is actually inside them. It
  also unpacks the wheel and runs the benchmark out of it, which is
  what a PyPI install does. All 8 cases fail against the 0.4.18
  `package-data` declaration and pass against the new one.

### Changed

- `build` is now listed in the `dev` extra, so the packaging test can
  run from a fresh checkout.

## [0.4.18] - 2026-11-01

### fix

- **The BM25 channel no longer publishes a score that collapses to
  zero.** SQLite's FTS5 `bm25()` computes the classic inverse document
  frequency `log((N - n + 0.5) / (n + 0.5))` and **clamps every
  non-positive idf to `1e-6`** (see `fts5_aux.c` in the SQLite source
  tree). A query term present in 49 % of the corpus keeps a real idf;
  one present in 51 % has its weight annihilated — a factor of ~40 000
  between two terms that are almost equally discriminative.

  This is not a corner case for Loop Memory. The FTS5 mirror uses the
  `trigram` tokenizer, so every CJK run contributes sliding trigrams,
  and a trigram like `知识图` occurs in more than half of any
  knowledge-graph-heavy corpus. The visible symptom was the 0.4.15
  evidence chain reporting **`bm25: 0.0`** — a headline feature
  telling the user "this hit because bm25 0.0" for every CJK query
  whose terms are common. Reproduced on a 13-document store: the raw
  FTS5 score was `2.07e-06`, which the evidence chain rounds to
  `0.0`.

  The published channel score is now a textbook BM25 (`k1 = 1.2`,
  `b = 0.75`) with the **Lucene / BM25+ idf**
  `log(1 + (N - n + 0.5) / (n + 0.5))`, which is strictly positive for
  every term. The scale cannot collapse, and the only remaining
  discriminators are term frequency (with saturation) and document
  length normalisation, so a corpus in which a query term is common
  still ranks correctly and still reports a meaningful number.

- **Exact matches now outrank scattered trigram matches.** A document
  that contains the query **verbatim** is promoted ahead of one that
  merely contains the same boundary trigrams in a different
  arrangement. This is the transferable half of the
  `rohitg00/agentmemory` v0.9.31 fix (2026-10-26): agentmemory
  stopped letting a prefix expansion re-count an exact match and
  reported strict recall-all@5 **65.74 % → 84.68 %** (+18.94 pp) on
  its documented BM25 development evaluation. Before this change the
  verbatim answer was usually ranked *second*, because FTS5's length
  normalisation preferred a shorter note that mentioned the same
  trigrams.

- **The `LIKE` fallback and the FTS5 hits are finally on the same
  scale.** A `LIKE`-only hit used to publish the memory's
  `importance` (0.5 by default) under the name `bm25`, so the two
  branches of the same channel could not be compared and the evidence
  chain reported an *importance* value as if it were a relevance
  score. Both branches are now scored by the same lexical scorer, and
  a document that matches more of the query always scores at least as
  high as one that matches fewer terms.

- **The candidate set is unchanged.** The fix re-ranks; it does not
  add or drop documents. The FTS5 query and the `LIKE` fallback still
  decide *what* is retrievable, exactly as before — only the order and
  the score change. A query with no term the trigram tokenizer can
  represent (fewer than three characters) keeps the legacy behaviour
  untouched.

### feature

- **`loop-memory bench` — a deterministic retrieval-quality
  benchmark** (audit 2026-11-01, weekly ecosystem sync). Loop Memory
  shipped hybrid retrieval in 0.3.x and never measured whether the
  lexical channel ranked anything sensibly. The new command scores
  the channel against a fixed, versioned fixture (30 memories, 12 wiki
  pages, 11 judged queries) and reports **recall@1 / recall@3 /
  recall@5, MRR@10 and nDCG@10**, together with the fixture's
  revision number and the SHA-256 of its bytes so a report says
  exactly which corpus it scored.

  The methodology is `rohitg00/agentmemory` v0.9.31's: a fixed corpus
  with an explicit revision, the fixture's content hash recorded in
  every report, and an explicit statement of what the numbers do *not*
  prove. The run is fully offline — **no provider API is called, so it
  costs $0 and needs no network** — and it builds its store in a
  throwaway temporary directory, never touching the user's database.

  ```
  loop-memory bench                       # text report
  loop-memory bench --json                # machine-readable report
  loop-memory bench --out report.json     # save it
  loop-memory bench --compare report.json # per-metric delta vs. a baseline
  ```

  The report also carries a **diagnostic**: the raw FTS5 score is
  reported next to the repaired one, and the shipped fixture keeps one
  query (`知识图谱`) whose every term is clamped onto SQLite's `1e-6`
  floor. The defect therefore stays visible in the report instead of
  being quietly fixed and forgotten — and
  `tests/test_bench_2026_11_01.py` asserts that at least one query
  still trips the degenerate-scale detector.

  Measured on the shipped fixture (revision 2, SHA-256
  `417c4b5f…`):

  | Metric | Before | After |
  | --- | --- | --- |
  | `mrr@10` | 0.6061 | **1.0000** |
  | `recall@1` | 0.2273 | **0.9545** |
  | `recall@3` | 1.0000 | 1.0000 |
  | `ndcg@10` | 0.7078 | **1.0000** |

  These are *development retrieval results over a synthetic corpus*,
  not held-out answer accuracy on a real user corpus — the limitation
  is stated in every report, not just here.

### performance

- The lexical rescoring costs **+1.7 ms to +3.0 ms** per
  `recall_hybrid()` call on a 2 509-memory corpus (CJK queries:
  unchanged; multi-term Latin queries: the largest delta). The corpus
  statistics come from the FTS5 mirror that is already indexed, and
  the three queries the scorer needs share **one** SQLite connection
  (opening one costs ~0.45 ms on this workload).

### test

- **37 new regression cases** in `tests/test_lexical_ranking_2026_11_01.py`
  (21) and `tests/test_bench_2026_11_01.py` (16). They cover the
  term extraction, the exact-match rule, the replacement idf, the
  degenerate-scale detector, the evidence-chain symptom
  (`bm25` must not round to `0.0` for a CJK query), the unchanged
  candidate set, the legacy path for un-scorable queries, the
  benchmark's determinism, its fixture pinning, its limitations text,
  and the CLI's `--json` / `--out` / `--compare` modes.
- Suite: **995 passed / 4 skipped** (was 958 / 4), ruff clean.

## [0.4.17] - 2026-10-25

### fix

- **A dry-run dream pass no longer writes to the database.**
  `loop-memory dream` (and `POST /api/v1/dream`) without `"apply":
  true` documented itself as "nothing is written unless
  `apply=True`" — but the pass's first stage called
  `MemoryStore.rescore_all()` unconditionally, which rewrote the
  `memories.score` column of **every** row. The dry run therefore
  mutated the store it was supposed to only inspect. The expiry and
  merge decisions were correctly left unapplied; the score decay was
  not.

  `rescore_all()` now takes a `dry_run` flag: it computes every new
  score and reports how many rows *would* change, but issues no
  `UPDATE`. The dream pass runs it with `dry_run=not apply`, so a dry
  run still reports the size of the decay job (`rescored`) while
  touching nothing. Existing callers (`cognitive_sleep`, `evolution`,
  `consolidate`, the `rescore` CLI, the admin routes) are unaffected —
  the default is still `dry_run=False`.

  The contract wording is now exact rather than aspirational: a dry
  run changes **no memory data** (no expiry, no supersession, no
  rescore). The single write it still performs is one
  `cognitive_audit` row per proposed action, with `action="suggest"`
  instead of `"applied"` — that row *is* the reviewable plan the
  dashboard shows before you commit, and `record_audit=False`
  suppresses even it.

### test

- **3 new regression cases** in `tests/test_dream_2026_10_25.py`:
  `test_dry_run_does_not_touch_the_score_column`,
  `test_apply_does_rescore`, and
  `test_rescore_all_dry_run_writes_nothing`. The pre-existing
  `test_dry_run_writes_nothing` only asserted that `invalid_at` was
  untouched, which is why the score write slipped through it.
- Suite: **958 passed / 4 skipped** (was 955 / 4), ruff clean.

### internal

- `publish.yml` now sends `make_latest` as a JSON **boolean**
  (`gh api -F`) instead of a JSON **string** (`gh api -f`). GitHub's
  release API ignores the string form, so the "Publish release + mark
  as latest" step returned 200 and reported success while promoting
  nothing — `/releases/latest` kept pointing at v0.4.14 through the
  0.4.16 ship. The step now also re-reads `/releases/latest` and
  fails the job when the tag does not match, instead of trusting the
  exit code. Landed on `main` after the `v0.4.16` tag, so it does not
  alter the published 0.4.16 artefact.

## [0.4.16] - 2026-10-25

### feature

- **Subject-key logical fact slots** + **`latest_only` recall** +
  **the "dream" sleep-time consolidation pass** (audit 2026-10-25, weekly
  ecosystem sync — Mem0 v2.2.1 "Dream", arXiv 2605.27366 "In Defense of
  Forgotten", Zep/Graphiti temporal edges, Letta memory blocks).

  **Subject keys.** A new nullable `subject_key` column on `memories`
  names the *logical slot* a fact occupies (`"editor.preference"`,
  `"user.timezone"`). Two memories carrying the same
  `(subject_key, agent_id, user_id)` are two *versions* of one fact, not
  two independent facts. `upsert_memory(subject_key=...)` makes the new
  row the live version and soft-supersedes the previous one with a
  `superseded_by` pointer — the history survives, so
  `recall_as_of()` can still answer "what did we believe last week?".
  The content-hash dedup path is now slot-aware: two *different* slots
  that happen to hold the same text stay two separate rows.
  `SCHEMA_VERSION` bumped 12 → 13 with an idempotent `ALTER TABLE` +
  partial-index guard so a pre-0.4.16 DB upgrades in place.

  **`latest_only` retrieval.** Mem0 v2 ships
  `SearchMemoryOptions.latest_only` / `GetAllMemoryOptions.latest_only`
  so a caller can ask for "the current answer" instead of "every version
  of the answer". `recall()` and `recall_hybrid()` gained a
  `latest_only=False` flag that collapses the result in three layers:
  1. *current truth only* — rows whose validity window does not contain
     `now` are dropped (this is what makes the dream pass's soft expiry
     observable without changing the 0.4.15 default-recall contract);
  2. *subject-key collapse* — a slot resolves to its newest **live** row,
     looked up in the store rather than in the candidate list, so a
     stale version never comes back just because it matched the query
     better;
  3. *near-duplicate collapse* — paraphrases cluster by token Jaccard
     (default 0.85) and the newest row wins.

  Wired through `GET /api/recall?latest_only=1`,
  `GET /api/v1/recall?latest_only=1`, `loop-memory recall
  --latest-only`, and `MemoryClient.recall(latest_only=True)`.

  **The dream pass.** New `loop_memory/jobs/dream.py` implements the
  sleep-time consolidation Mem0 v2 calls the "Dream" — deterministic,
  zero-dependency, and **non-destructive**:

  - *decay* — rescore every row with the existing half-life model;
  - *utility-aware selective forgetting* — a row past its deadline (its
    own `ttl`, or the sweep's `ttl_days` horizon) is judged on
    **utility** = `0.45 × importance + 0.30 × usage + 0.25 × recency`.
    Low-utility rows are **soft-expired** (`invalid_at` stamped, row
    kept, history kept); high-utility rows are *protected* and reported
    as such. Age alone never decides;
  - *near-duplicate consolidation* — near-identical rows are merged
    through `merge_memories()`, which appends the loser into the winner
    and writes a supersession pointer instead of deleting.

  Exposed as `loop-memory dream [--apply] [--json] [--ttl-days D]
  [--utility T] [--half-life D] [--similarity S] [--limit N]` and
  `POST /api/v1/dream`. The pass is a **dry run by default** — nothing
  is written without `--apply` / `"apply": true`. Every decision is
  recorded in `cognitive_audit` so the dashboard can show and revert it.

  Source pattern: Mem0 v2.2.1 Dream + ADD-only architecture
  (mem0ai/mem0, 2026-09-25) + "In Defense of Forgotten: TTL-aware
  Memory for Long-Horizon Agents" (arXiv 2605.27366) + Zep/Graphiti
  bi-temporal edges — *pattern only, no code copied*.

### improvement

- **Fixed a real defect in the hybrid recall path.** The BM25, LIKE
  fallback and semantic channels did not filter `superseded_by`, so
  `recall_hybrid()` — the production path used by the CLI, the MCP
  server and the dashboard — happily returned *both* versions of a
  superseded fact, contradicting the documented contract that
  `recall()` has always had. All three channels now exclude superseded
  rows, which is also what makes the new `latest_only` semantics
  correct on the hybrid path.
- **`MemoryStore.expire_memory(mid, at=None)` / `revive_memory(mid)`**
  — the store-level soft-expiry primitives. `expire_memory()` stamps
  `invalid_at` without deleting; `revive_memory()` clears it. 0.4.15
  introduced the `invalid_at` column but nothing wrote to it — the
  dream pass is its first producer.
- **`memory_stats()`** now reports `subject_key`, `ttl`, `valid_at`,
  `invalid_at` and a derived `ttl_state` (`active` / `expiring` /
  `ttl` / `expired` / `persistent`), so an operator can tell a
  TTL-expired row apart from a dream-expired one.
- **`list_memories(order="asc")`** — the dream sweep needs the rows
  closest to their deadline, not the newest ones.
- **Every recall hit exposes `subject_key`** so a UI can render
  "this is version 3 of `editor.preference`".

### test

- **77 new regression cases** across four files:
  - `tests/test_subject_key_2026_10_25.py` (16) — supersession chain,
    slot-scoped dedup, history survival, legacy-DB migration.
  - `tests/test_latest_only_2026_10_25.py` (14) — the three collapse
    rules, the unchanged default contract, budget interaction.
  - `tests/test_dream_2026_10_25.py` (26) — utility blend, dry run vs
    apply, protection of frequently-recalled rows, near-duplicate merge,
    audit trail, expire/revive primitives.
  - `tests/test_dream_cli_http_2026_10_25.py` (21) — CLI, HTTP and SDK
    surfaces.
- Suite: **955 passed / 4 skipped** (was 878 / 4), ruff clean.

## [0.4.15] - 2026-10-18

### feature

- **Content-hash dedup** + **bi-temporal validity window** + **evidence chain**
  + **`@agent_memory` decorator** (audit 2026-10-18, weekly ecosystem sync —
  Cognee 1.0, Mem0 v2, Zep/Graphiti, Letta).  Three new columns on the
  ``memories`` table:
  - ``content_hash`` — SHA-256 of normalised text (strip + lower). New partial
    index ``idx_mem_content_hash`` keeps dedup O(1) even on million-row
    stores. Backfilled for every legacy row in the 11 → 12 migration.
  - ``valid_at`` — epoch the memory becomes active. Defaults to the row's
    ``created_at`` so existing callers see no behaviour change.
  - ``invalid_at`` — epoch the memory expires. ``NULL`` means still
    open-ended (the common case); a non-null value softly expires the
    memory without DELETEing it so the audit trail stays intact.

  ``SCHEMA_VERSION`` bumped 11 → 12 with idempotent ``ALTER TABLE`` /
  partial-index / backfill guards so a pre-0.4.15 DB upgrades in-place
  on next open.

  New ``upsert_memory(valid_at=, invalid_at=, dedup=)`` parameters:
  - ``valid_at`` / ``invalid_at`` set the bi-temporal window explicitly.
  - ``dedup=False`` opts out of content-hash dedup for episodic event
    streams that want one row per push.

  New ``recall()`` and ``recall_hybrid()`` ``as_of_ts`` parameter
  (float epoch OR ISO-8601 string). When set, both methods additionally
  drop memories whose ``valid_at > as_of`` or ``invalid_at <= as_of``.
  Complements the existing ``recall_as_of()`` supersession-chain walk.

  Every recall hit now carries ``evidence: [{field, value, weight}]`` —
  the Cognee / Mem0 evidence-citation pattern, kept zero-dep. The hybrid
  path exposes per-channel scores (``bm25``, ``semantic``, ``entity``,
  ``rrf_total``) and the legacy path exposes lexical signals (``text_match``,
  ``tag_match``, ``high_importance``, ``high_score_field``, ``high_recall_count``).

  New ``loop_memory.decorators`` module with two decorators:
  - ``@agent_memory(store, agent_id=, limit=)`` — wraps a callable so
    every invocation recalls top-k relevant memories before the body
    runs and writes a fresh ``kind="interaction"`` memory after. The
    recall is injected as a ``memory_context`` keyword when the function
    declares it; otherwise the recall list is attached to dict returns
    under ``memories``. Store failures never break the wrapped call.
  - ``remember(store, text, ...)`` — one-shot sugar for seeding memory
    at import time.

  Source pattern: Cognee 1.0 ECL pipeline + Mem0 v2 hybrid fusion +
  Zep/Graphiti bi-temporal validity fields + Letta block-memory (pattern
  only, no code copied).

### improvement

- **BM25 LIKE fallback now falls through to per-token OR-LIKE** when the
  whole-string match returns nothing.  Natural-language questions like
  "What is the deploy process?" now hit stored facts even when FTS5
  trigram can't match quoted exact phrases.  The legacy whole-string
  LIKE path runs first so existing callers see byte-identical behaviour
  for short, exact queries.

### internal

- New ``fuse_rrf_with_channels()`` in ``storage.retrieval`` is a strict
  superset of ``fuse_rrf()``: same RRF algorithm + per-channel score
  breakdown so the evidence chain can attribute scores to BM25 /
  semantic / entity channels.  ``fuse_rrf()`` is preserved unchanged.

### tests

- 59 new regression cases across:
  - ``tests/test_content_hash_dedup_2026_10_18.py`` — content-hash
    dedup + bi-temporal columns + as_of_ts + evidence chain (27 cases).
  - ``tests/test_decorators_2026_10_18.py`` — ``@agent_memory`` +
    ``remember()`` including store-failure tolerance + multi-turn
    recall (18 cases).
  - ``tests/test_retrieval_channels_2026_10_18.py`` —
    ``fuse_rrf_with_channels`` + per-token LIKE fallback (14 cases).

## [0.4.14] - 2026-10-12

### feature

- **New ``loop-memory doctor`` deep store-health check**
  (audit 2026-10-12).  Ten diagnostic checks — ``db_exists``,
  ``db_integrity``, ``schema_version``, ``audit_triggers``,
  ``audit_log_writable``, ``audit_log_size``, ``hooks_installed``,
  ``version_consistent``, ``wiki_no_orphans``,
  ``recall_paths_works`` — report ``ok``/``info``/``warn``/``error``
  for the live ``MemoryStore``.  ``--fix`` auto-repairs the
  ``audit_triggers`` check (the only one where a missing trigger
  has a safe known fix).  ``--json`` emits a stable shape for
  CI.  ``--list`` prints the check function names without touching
  the store.  ``--verbose`` shows ``info``-level checks.  Exit
  code ``1`` on any ``error`` status, ``0`` otherwise.  Source
  attribution: ``cortexkit/magic-context doctor`` auto-diagnostic
  pattern (MIT, 2026-10-12, stdlib-only — we re-implement from
  scratch against our own ``MemoryStore``) + ``dsh-memento``
  write-approval-gate pattern (Apache-2.0, 2026-10-12).

### fix

- **Python 3.14 chained ``store._conn().__enter__()`` no longer
  closes the connection mid-query** (audit 2026-10-12).  Under
  Python 3.14, a chained ``_GeneratorContextManager.__enter__()``
  on a temporary object is garbage-collected immediately,
  triggering the ``finally`` block and closing the underlying
  ``sqlite3.Connection`` before ``.execute(...)`` runs.  Both
  call sites (``_check_db_integrity`` and ``apply_fix`` for
  ``audit_triggers``) now use the explicit ``with`` form.  This
  was uncovered while dogfooding the new ``doctor`` command
  against the live store.

## [0.4.13] - 2026-10-05

### feature

- **Recall token / char budget cap** (audit 2026-10-05).  New
  ``max_chars`` parameter on ``MemoryStore.recall()``,
  ``recall_paths()``, ``recall_hybrid()``, and
  ``recall_as_of()`` caps the *total* payload across all
  returned hits.  When the budget is exceeded the lowest-ranked
  hit is shrunk first, then the next-lowest, and so on, so the
  top-scoring hits always keep their full body.  Default
  ``None`` preserves the byte-identical legacy payload.  Source
  attribution: ``vectorize-io/hindsight v0.10.2`` "concise
  extraction by default, configurable and synced" (Apache-2.0,
  2026-09-29) + ``aiming-lab/SimpleMem`` ICML'26 semantic-
  lossless-compression (Apache-2.0, 2026-10-04) +
  ``mem0ai/mem0 v2.2.0`` "User Profiles" shape (Apache-2.0,
  2026-09-23).

- **Unify the OpenViking-style ``level=0|1|2`` tiered-loader
  knob across every recall method** (audit 2026-10-05).
  ``MemoryStore.recall_hybrid()`` already accepted ``level``
  (audit 2026-09-13).  ``recall()``, ``recall_paths()``, and
  ``recall_as_of()`` now accept the same knob so an MCP / CLI /
  HTTP caller can ask for the L0 abstract ladder rung inline
  (titles + tags + abstract only, never full ``text`` /
  ``body``) without routing through ``recall_paths()``
  separately.  Source attribution: ``volcengine/OpenViking``
  tiered-loader (AGPLv3, 2026-10-02) — same idea, our
  MIT-compatible implementation.  (The *pattern* is not
  copyrightable, only code is.  No code copied.)

- **HTTP / CLI / SDK surface**:
    * ``GET /api/recall?max_chars=N&level=0|1|2`` threads both
      knobs through.  The response carries ``max_chars`` so a
      caller can confirm the budget was honoured.
    * ``GET /api/recall/outline?max_chars=N`` caps the abstract
      chip-stream total.
    * ``loop-memory recall <query> --max-chars N --level 0|1|2``
      on the CLI; ``loop-memory recall-paths <query> --max-chars N``
      on the outline variant.
    * ``LoopMemoryClient.recall(..., max_chars=..., level=...)``
      on the HTTP-backed and in-process SDK clients.
    * ``tool_recall`` on the MCP stdio server now accepts
      ``max_chars`` + ``level`` arguments.

### internal

- **26 new regression cases** this cycle
  (``tests/test_recall_budget_2026_10_05.py`` — 7 unit tests on
  ``_truncate_to_budget()`` + 6 store-level tests on
  ``recall()`` / ``recall_paths()`` / ``recall_hybrid()`` /
  ``recall_as_of()`` + 4 HTTP route tests + 4 CLI surface
  tests + 2 SDK-shape regression tests via the store layer +
  3 integration tests on the joined cap semantics).  Total
  test count now **787** (was 761).
- **No new third-party dependency.**  Both patterns (budget
  cap, level unification) are stdlib-only.  No new pip
  extras enabled.  No new submodule.
- **Watchlist updated**:
  ``TencentCloud/tencentdb-agent-memory`` (watch-only, per the
  2026-09-13 + 2026-09-20 + 2026-09-27 + 2026-10-05 cycles),
  plus the new ``cogstate-eng/memory-eternal`` 404 marker.
  The ``thecolourfoundation/rune`` Git-as-memory-substrate
  thesis stays deferred.  ``volcengine/OpenViking`` is rejected
  (AGPLv3 incompatible with MIT; pattern-only).
- See ``docs/research/2026-10-05.md`` for the full weekly
  survey (17 projects + 3 academic papers across the
  2026-09-28 → 2026-10-04 window).

## [0.4.12] - 2026-09-27

### feature

- **OKF v0.2 bundle import** as the symmetric counterpart to
  ``export-okf`` (audit 2026-09-27).  ``MemoryStore.import_okf()``
  walks an OKF bundle directory (``index.md`` + ``pages/*.md``)
  and upserts each page as a wiki row keyed on
  ``(scope, slug)``.  CLI: ``loop-memory import-okf <in_dir>
  [--scope S] [--dry-run] [--skip-conflicts]``.  HTTP:
  ``POST /api/import/okf`` with ``{in_dir, scope?, dry_run?,
  skip_conflicts?}``.  The path-safety guard from 0.4.10
  (``_safe_resolve_path``) is reused unchanged so the live DB
  + system dirs remain off-limits.  Source attribution:
  ``thecolourfoundation/rune`` HN launch (MIT, 2026-09-25) +
  ``okf-memory/okf-agent-memory`` Issues #12-#15 (MIT,
  2026-09-22 → 2026-09-25) + ``Deja-Vu`` HN front-page (MIT,
  2026-09-24) + Google OKF v0.2 spec (Apache-2.0, 2026-09-01).

- **DB-level ``audit_log`` enforcement via SQLite triggers**
  (audit 2026-09-27).  Today, the audit trail was a Python-
  level invariant — a writer that opened the SQLite file with
  the stdlib ``sqlite3`` module directly could
  ``UPDATE memories SET body=...`` and leave no audit row.
  The new ``MemoryStore._install_audit_triggers()`` installs
  12 SQLite triggers (``trg_*_ai``/``_au``/``_ad`` on
  ``memories`` / ``wiki_pages`` / ``relations`` /
  ``consolidation_runs``) that append to ``audit_log`` in the
  same transaction.  The Python-level audit writes are kept
  (so the ``actor`` field carries caller context like
  ``loop-memory CLI`` or ``serve``); the DB trigger is the
  **floor** — even a raw ``sqlite3`` writer cannot skip the
  audit row.  New ``MemoryStore.list_audit_log()`` reads the
  log with the same shape as ``list_audit`` (cognitive_audit).
  ``GET /api/stats`` now reports ``audit_log`` and
  ``audit_triggers`` counts.  Source attribution:
  ``cogstate-eng/memory-eternal v0.4.3`` ``enforceAudit()``
  pattern (MIT, 2026-09-23).

### internal

- **31 new regression cases** this cycle
  (``tests/test_import_okf_2026_09_27.py`` — 22 tests across
  the slug helper, frontmatter parser, store-level
  ``import_okf``, CLI handler, and HTTP route; plus
  ``tests/test_audit_triggers_2026_09_27.py`` — 9 tests
  covering trigger installation, idempotent re-open, and
  direct-SQL bypass coverage).  Total test count now 761 +
  33 subtests.
- **No new third-party dependency.** Both features are
  stdlib-only.  No new pip extras enabled.  No new submodule.
- **SCHEMA_VERSION bump** ``10`` → ``11`` (with the audit_log
  table + 12 triggers added on every store open; the existing
  ``schema_meta`` upsert makes a downgrade loud).
- **Watchlist added this cycle:**
  ``thecolourfoundation/rune`` (Git-as-memory substrate
  thesis) — **deferred** for 0.4.13 / 0.5.0.
- See ``docs/research/2026-09-27.md`` for the full weekly
  survey (15 projects + 4 academic papers across the
  2026-09-20 → 2026-09-27 window).

## [0.4.11] - 2026-09-24

### patch

- **`PRAGMA busy_timeout=5000` on every store connection**
  (audit 2026-09-24). The previous default of 0 ms meant a
  concurrent writer (watcher thread + serve thread + scheduler)
  could fail with ``OperationalError: database is locked``
  immediately. SQLite now retries internally for up to 5 s
  before raising, so a brief contention burst no longer surfaces
  as a 500. Also sets ``sqlite3.connect(timeout=5.0)`` so the
  *connect* call honours the same budget.

- **Operational probes**: new ``GET /api/healthz`` (liveness,
  no DB access) and ``GET /api/readyz`` (readiness, runs
  ``PRAGMA quick_check`` with a 1 s budget). Both are public
  (no Bearer token required) so a Kubernetes ``livenessProbe``
  / launchd keepalive can hit them without provisioning
  credentials. ``/api/readyz`` returns 503 when the DB is
  unreachable so a load balancer can take a degraded loop-memory
  out of rotation.

7 new regression cases pin both fixes. Total: 730 passed
(was 723). Ruff clean. Secret-scan clean.

## [0.4.10] - 2026-09-23

### patch

- **Path-safety guard for export / snapshot endpoints**
  (audit 2026-09-23). Added
  ``loop_memory.serve.routes._shared._safe_resolve_path`` and wired
  it into the five endpoints that accept a user-supplied path:
  ``POST /api/export/okf`` (0.4.9), ``POST /api/v1/export``,
  ``POST /api/v1/import``, ``POST /api/snapshot``,
  ``POST /api/snapshot/restore``. The helper refuses any path
  that (a) resolves to the live SQLite store or its WAL/SHM
  sidecar, (b) sits inside a system / sensitive directory
  (``/etc``, ``/usr``, ``/System``, ``~/.ssh``, ``~/.aws``,
  ``~/.gnupg``), or (c) has a non-existent parent on write.
  This closes a path-traversal vector that the local-only auth
  middleware (which is a no-op when no bearer token is set)
  left open. macOS per-user temp (``/private/var/folders/...``)
  is allow-listed so the install-smoke tests still pass.

- **Bounded LLM response cache** (audit 2026-09-23).
  ``EvolutionConsolidator._cache`` (jobs/evolution.py) and
  ``LLMConsolidator._cache`` (jobs/llm_consolidate.py) used to
  grow without bound: TTL made entries stale but they were never
  evicted, so a long-running consolidation pass leaked memory.
  Both caches are now hard-capped at 256 entries with FIFO
  eviction on overflow. New ``_MAX_CACHE_SIZE`` constant + tests.

- **``subgraph_for`` honours ``max_hops``** (audit 2026-09-23).
  Previously the function accepted a ``max_hops`` keyword but
  always walked exactly one ``related_entities`` hop. The
  default is unchanged (1 hop) so existing callers see no
  behaviour delta; callers passing ``max_hops >= 2`` now get
  the multi-hop BFS walk they asked for. ``max_hops`` is
  hard-capped at 8 so a typo cannot fan out across the whole
  graph.

29 new regression cases pin all three fixes.

## [0.4.9] - 2026-09-20

### patch

- **OKF v0.2 bundle export** (audit 2026-09-20,
  Google OKF v0.2 spec, Apache-2.0, 2026-09-01 +
  akitaonrails/ai-memory 2.0, MIT, 2026-09-02 +
  okf-memory/okf-agent-memory, MIT, 2026-09-06).
  `MemoryStore.export_okf(out_dir, scope_filter=None)`
  writes one `.md` file per wiki page under
  `<out_dir>/pages/<slug>.md` plus an `index.md`
  index, with YAML frontmatter on every page so an
  OKF-aware tool can ingest the bundle without
  re-parsing the body. Field mapping:
  `wiki_pages.title` → `title`, `wiki_pages.summary`
  → `description`, `wiki_pages.tags` → `tags`,
  `wiki_pages.updated_at` → `generated.at`,
  `wiki_pages.run_id` (or `loop-memory`) →
  `generated.by`, `wiki_pages.evidence_ids` →
  `sources[].resource`, `auto_classification.kind`
  → `type`. CLI surface:
  `loop-memory export-okf <out_dir> [--scope SCOPE]`.
  HTTP route: `POST /api/export/okf`.

- **Bi-temporal `as_of` recall** (audit 2026-09-20,
  loomcycle v1.33-v1.49, Apache-2.0, 2026-09-15,
  RFCs BL/BS/BU/BV/BW).
  `MemoryStore.recall_as_of(query, as_of_ts, ...)`
  answers the bi-temporal question "what did we
  know about this query at that moment?" —
  memories created after `as_of_ts` are invisible,
  and a superseded memory walks its `superseded_by`
  chain to determine whether the invalidation had
  happened by then. `as_of_ts` accepts a float epoch
  OR an ISO-8601 string. CLI surface:
  `loop-memory recall <q> --as-of <ISO|epoch>`.
  HTTP route: `GET /api/recall?as_of=...` (when
  set, the response carries `mode: "as_of"` so a
  caller can tell apart legacy/hybrid/as_of).
  Pre-0.4.9 contract is preserved byte-for-byte
  when the param is absent.

## [0.4.8] - 2026-09-13

### patch

- **L0 outline recall** (audit 2026-09-13,
  `tigerless-labs/agent-memory v0.3.0` recall-ladder pattern,
  MIT). `MemoryStore.recall_paths(query, limit=12, ...)`
  returns the same ranked lists as `recall()` but each hit
  carries only `id` + `kind` + `abstract` (≤ 80 chars) +
  `score` + `why` — never the full `text` / `body`. This
  is the L0 rung of the recall ladder; the L1 rung is the
  existing `GET /api/memories/{id}` route. The L0 listing
  does not bump `memory_signals.recall_count` by default
  (the agent hasn't decided to read the body yet), but
  callers can opt in with `bump_signals=True`. CLI
  surface: `loop-memory recall-paths <query> [--limit N]`
  and the new `--outline` flag on the existing
  `loop-memory recall <query>` subcommand. HTTP route:
  `GET /api/recall/outline?query=…&limit=…`. Pin: 16 cases
  in `tests/test_recall_paths.py` + 9 cases in
  `tests/test_cli_recall_paths.py` + 4 cases in
  `tests/test_routes_audit_2026_09_13.py`.
- **Per-agent identity bootstrap** (audit 2026-09-13, Mem0
  CLI `init --agent <name>` pattern, Apache-2.0). New
  `agents(name PRIMARY KEY, scope, created_at,
  last_seen_at, hooks_installed)` table (SCHEMA_VERSION
  "9" → "10"). `MemoryStore.register_agent(name, scope,
  hooks_installed)` is idempotent (re-registration just
  bumps `last_seen_at`); `list_agents()` returns the full
  index sorted by `last_seen_at DESC`;
  `touch_agent(name)` is a silent no-op for unknown names.
  New CLI: `loop-memory init --agent <name>
  [--install-hooks]`. New HTTP routes: `GET /api/agents`,
  `POST /api/init/agent`. The existing `install-hooks`
  flow also calls `register_agent()` for codex/claude/
  hermes on every successful install so the per-agent
  index stays in sync with which CLIs the user actually
  runs. Pin: 14 cases in `tests/test_agents_init.py` +
  8 cases in `tests/test_cli_init.py` + 6 cases in
  `tests/test_routes_audit_2026_09_13.py`.

### research

- See `docs/research/2026-09-13.md` for the full
  weekly research doc (269 lines). Two patterns adopted
  (above); the rest deferred or watchlisted.

## [0.4.7] - 2026-09-06

### Patch

- **Per-memory lifetime stats** (audit 2026-09-06, agentmemory
  v1.3.0 pattern, slimmed down). `MemoryStore.memory_stats(mid)`
  joins `memories` with `memory_signals` and returns a flat dict
  (`recall_count`, `positive`, `negative`, `last_recalled_at`,
  `last_feedback_at`, `age_seconds`, `superseded_by`, etc.) so a
  user can ask "is anyone still recalling this memory?" without
  cracking open the SQLite file. The `text` field is truncated
  at 240 chars (with `...`) so a 10-KB memory does not blow up
  the response. New CLI: `loop-memory memory-stats <id>` (with
  optional `--prefix` for short-id lookup). New HTTP route:
  `GET /api/memories/{mid}/stats`. Pin: 11 cases in
  `tests/test_memory_stats.py` + 5 cases in
  `tests/test_cli_memory_stats.py`.
- **Portable SQLite snapshot** (audit 2026-09-06, codexa-memory
  v0.2.0 pattern, slimmed down). Two new module-level helpers
  in `loop_memory.storage.snapshot`:

    - `snapshot(store, out_path)` writes a single-file SQLite
      copy of the live store, stamped with a `snapshot_magic`
      header row in `schema_meta` so a future restore can refuse
      a wrong-project file. Uses `sqlite3.Connection.backup()`
      plus `journal_mode=DELETE` so the destination ends up as
      one self-contained `.memory.sqlite` file (no WAL sidecar
      to confuse a reader).
    - `restore(store, in_path)` re-hydrates the snapshot into
      the current store via `INSERT OR REPLACE` on every PK
      (idempotent), in FK-order so child tables never trip a
      constraint. Refuses wrong-magic / missing files loudly
      so the CLI surfaces a useful error instead of silently
      corrupting the destination store. Skips transient tables
      (`schema_meta`, `llm_audit`, `auth_tokens`,
      `write_guard_drops`) so a restore on top of an existing
      store never clobbers the live store's own counters.

  New CLI: `loop-memory snapshot <out.memory.sqlite>` /
  `loop-memory restore <in.memory.sqlite>`. New HTTP routes:
  `POST /api/snapshot` and `POST /api/snapshot/restore`. Pin:
  11 cases in `tests/test_snapshot.py` + 6 cases in
  `tests/test_cli_snapshot.py`.
- **MCP / cross-MCP client vocabulary note**. Documented the
  mapping between hypemelse/memory-mcp v0.4.0's MCP tool names
  and Loop Memory's SDK methods in
  `docs/universal-agent-memory.md` so a user moving from
  hypemelse to Loop Memory finds the mapping without opening
  an issue. No code rename this cycle (would break every
  Loop Memory MCP consumer); defer to a cycle where repeated
  requests appear in the issue tracker.

## [0.4.6] - 2026-08-30

### Patch

- **Memory supersession chain** (audit 2026-08-30, Mem0 v2.0.19
  Dream pattern, slimmed down). `merge_memories()` no longer
  silently `DELETE`s the loser — it writes an explicit
  `superseded_by = <winner_id>` pointer on the loser row and
  also emits a `kind='supersede'` row in `cognitive_audit`
  inside the same transaction. `recall()` filters
  `superseded_by IS NULL` so callers see the latest view;
  the chain itself is queryable via three new methods:

  | Method | Purpose |
  | --- | --- |
  | `MemoryStore.list_superseded(superseded_by=None, limit=200)` | Enumerate losers (optionally filtered by winner) |
  | `MemoryStore.trace_supersession(target_id)` | Walk the chain from a memory id, oldest → newest, bounded to 64 hops |
  | `MemoryStore.supersession_count()` | Total superseded memories (for the dashboard) |

  `SCHEMA_VERSION` bumped "8" → "9". The new `superseded_by`
  column has a partial index so the recall filter is O(1) on
  large stores. Pinned by 16 new cases in
  `tests/test_supersession_chain.py` (chain traversal, audit
  emission in the same tx, refusal of re-merge on already-
  superseded pairs, 64-hop bound).
- **`loop-memory audit-supersede`** (audit 2026-08-30) — new
  CLI surface to walk / list the chain:

  ```bash
  loop-memory audit-supersede                       # every loser, newest first
  loop-memory audit-supersede --by <winner_id>      # only losers pointing at that winner
  loop-memory audit-supersede --target <id>         # walk the chain from a memory id
  loop-memory audit-supersede --limit 50            # paginate
  ```

  Pinned by 6 new cases in
  `tests/test_cli_audit_supersede.py`.
- **Recall provenance labels** (audit 2026-08-30, agentmemory
  v1.2.0 pattern). Every `recall()` memory hit now carries a
  `why: [...]` array naming the scoring signals that
  contributed. Labels are stable and additive; the numeric
  `score` is unaffected (provenance is metadata, never an
  input to ranking). CLI:

  ```bash
  loop-memory recall <query>             # default — unchanged output
  loop-memory recall <query> --verbose   # each hit annotated with `why: …`
  loop-memory recall <query> --limit 5   # --limit added alongside --verbose
  ```

  Labels used: `keyword_match`, `tag_match`,
  `high_importance`, `high_score_field`, `high_recall_count`,
  `short_query_boost`. Pinned by 10 new cases in
  `tests/test_recall_provenance.py` and 7 CLI cases in
  `tests/test_cli_recall_verbose.py`.
- **Cognitive `supersede` audit trail** — every successful
  `merge_memories()` now writes one `kind='supersede',
  action='applied'` row to `cognitive_audit` in the same
  transaction. `loop-memory audit --kind supersede` (existing
  surface) now surfaces these rows; the `loop-memory audit`
  audit query carries the winner id + append flag in
  `payload`. Pinned by the
  `SupersessionAuditEmissionTests` triplet in
  `tests/test_supersession_chain.py`.
- **Updated `tests/test_contradictions.py`** — the 3
  `merge` actions through `/api/contradictions/resolve` now
  expect the chain-aware shape (loser row stays, points at
  winner via `superseded_by`, score=0). `keepA` and
  `feedback ignore` actions still DELETE the loser — only
  the `merge` action carries the new audit-trail contract.
- **Research → [docs/research/2026-08-30.md](docs/research/2026-08-30.md)** —
  primary-source survey of agent-memory projects from
  2026-08-24 → 2026-08-30 (Mem0 v2.0.19, MemOS v1.0.0-M10,
  agentmemory v1.2.0, TencentDB / Team Memory, CodeAbra,
  Telemem, Compartment, etc.) with explicit `adopt` /
  `defer` / `reject` decisions for each.

## [0.4.5] - 2026-08-23

### Patch

- **`loop_memory.__version__` was stale at `"0.2.0"`** since
  the 0.3.0 line — every release from 0.4.0 → 0.4.4 shipped with
  `pip show loop-memory` reporting the real version but
  `import loop_memory; loop_memory.__version__` still saying
  `0.2.0`. `__init__.py` now reads the version from the installed
  distribution metadata (`importlib.metadata.version("loop-memory")`)
  with a `"0.0.0+source"` fallback for source checkouts — so
  `pip show` and `loop_memory.__version__` always agree. Pinned
  by 5 new cases in `tests/test_package_version.py`
  (`test_dunder_version_is_a_nonempty_string`,
  `test_dunder_version_is_not_stale_0_2_0`,
  `test_dunder_version_matches_installed_metadata`,
  `test_source_checkout_fallback_is_marker_not_silent_2_0`,
  `test_version_string_looks_like_a_pep440_version`).

## [0.4.4] - 2026-08-23

### Patch

- **`loop-memory rules --agent <name> --write`**: new CLI
  subcommand that installs the three-phase memory-discipline
  block (task start / mid-task / wrap-up) into the agent's
  rule file under the current working directory. Targets:

  | ``--agent`` | Path under cwd |
  | --- | --- |
  | ``codex``    | ``AGENTS.md`` |
  | ``claude``   | ``CLAUDE.md`` |
  | ``hermes``   | ``AGENTS.md`` |
  | ``openclaw`` | ``AGENTS.md`` |
  | ``generic``  | ``AGENTS.md`` |

  Safety: existing user content is **never overwritten** (the
  block is bracketed by an idempotency marker comment);
  ``--force`` refreshes the marker span in place without
  touching anything outside it. Pattern adopted from
  ``2672243194/agentbrain`` v0.4.3 (``agentbrain rules
  --agent … --write``). Pinned by 16 new cases in
  ``tests/test_cli_rules.py``.
- **Recall short-query ranking tightening**: when
  ``recall()`` is called with 1-2 tokens, an additional
  ``recall_count`` weight is applied to each candidate,
  capped at +30 % so a memory the user has actually
  surfaced before wins over a memory that only matches the
  substring. Long queries (3+ tokens) are unchanged — the
  lexical overlap is dense enough that the recall_count
  nudge would over-weight popular memories and hide
  fresh-but-relevant ones. Pattern adopted from
  ``topoteretes/cognee`` v1.5.1 / v1.5.2 ("Search
  relevance tuning for short and ambiguous queries").
  Pinned by 5 new cases in ``tests/test_short_query.py``
  covering boost-preference, cap-bound, long-query no-op,
  2-token boundary, and zero-recall no-change.

### Internal

- **Weekly ecosystem research**: ``docs/research/2026-08-23.md``
  covers the 2026-08-17 → 2026-08-23 window, with the Cognee
  v1.5.1 + v1.5.2 short-query + large-file-ingestion work,
  agentbrain v0.4.3 ``rules --write`` (adopted), Heimdall
  STRONG/WEAK verdict labels (deferred — needs a
  per-memory citation surface first), and MarkMem /
  distill-kura / syndicate-os as new peer projects.

## [0.4.3] - 2026-08-16

### Performance

- **Cognitive sweep N+1 fix**: ``MemoryStore.get_signals(memory_ids)``
  bulk-fetches ``recall_count`` / ``positive`` / ``negative`` for
  every memory in a single ``SELECT ... WHERE memory_id IN (?, ?, ...)``
  query, replacing the per-row ``get_signal`` round-trip the
  nightly ``cognitive_sleep`` sweep used to do. Net result for a
  ``limit=1000`` sweep: roughly 1000 SQL round-trips → 1. The old
  per-id helper was the only caller and was removed; every existing
  call site (``get_signal``) is unchanged. Pinned by 4 new cases in
  ``tests/test_universal_memory.py::GetSignalsBulkTests``.

### Patch

- **Cognitive sleep observability**: the report now carries
  ``stages`` (per-stage ``elapsed_ms`` for ``scan``, ``stale``,
  ``merge``, ``contradict``, ``apply``, ``audit``), ``aborted``
  (bool), and ``abort_reason`` (string naming the stage that
  fired the budget). A new ``progress: Callable[[str], None]``
  callback fires once per stage so the UI can render a live
  progress bar without polling. ``deadline_seconds`` bounds the
  sweep; on overrun the sweep returns early with ``aborted=True``
  and the audit row for any partial work. Mirrors the
  "fails loudly instead of quietly" convention from
  ``EverMind-AI/EverOS`` v1.2.3. Pinned by 5 new cases in
  ``tests/test_universal_memory.py::CognitiveSleepObservabilityTests``
  and 2 new HTTP-route cases in
  ``tests/test_universal_memory.py::CognitiveSleepRouteTests``.
- **LLM env-var overrides**: ``LLM_TEMPERATURE`` (float) and
  ``LLM_SEED`` (int) now reach the OpenAI-compat, Anthropic,
  Ollama providers (and the optional ``openai`` adapter) so a
  user can pin deterministic distillation globally without
  touching the behaviour config. Explicit ``kwargs`` still win,
  so every existing call site is unchanged; invalid env values
  fall back to the existing defaults with a warning. Pinned by
  11 new cases in
  ``tests/test_llm_providers.py::LLMEnvVarTests``.
- **Defensive ``is not None`` audit (cognitive_sleep)**: while
  reviewing the Mem0 v2.0.18 Oracle ``index_accuracy=0`` fix, the
  same truthiness-vs-``is not None`` bug class was found in our
  own ``deadline_at`` computation and corrected. Pinned by the
  new deadline test cases referenced above.

### Docs

- **Cognitive sleep section** updated with the new ``--deadline-seconds``
  flag and the report's per-stage observability. **New FAQ entry**
  documenting ``LLM_TEMPERATURE`` / ``LLM_SEED`` so the env-var
  knobs are discoverable from the README without grepping the
  source.

### Internal

- **Weekly ecosystem research**: ``docs/research/2026-08-16.md``
  covers the 2026-08-10 → 2026-08-16 window, with the Mem0
  defensive-validation batch (v2.0.18), Cognee v1.5.0 (large-scale
  migration + LLM env-var plumb), TencentDB v2.0.1-beta.2 (Codex
  CLI / WorkBuddy / dsh Memory-Proxy clients), and the new
  EverOS / MemOS watchlist additions.

## [0.4.2] - 2026-08-09

### Docs

- **README refresh**: added Table of contents near the top, a
  ``Supported agents`` matrix under "What it does" (4 shipped hooks +
  generic watcher CLI), and a generic-watcher row in the Auto-capture
  table. Brief callouts for ``Cognitive sleep`` (v7) and the
  ``Knowledge graph`` added under the Dashboard + Evolution
  consolidator section. Project layout rewritten to reflect the
  current package tree (was stuck on the v0.2-era inventory with
  "92 unit tests"). Duplicate ``Time-weighted scoring`` section
  removed (the legacy v1 0.35/0.65 formula; Scoring v2 supersedes it).
  New ``FAQ & troubleshooting`` section covers the eight most common
  install / setup / scale questions.

  Pinned by 7 new regression cases in ``tests/test_repo_framing.py``:
  TOC exists, Project layout mentions current modules, FAQ section
  exists, Auto-capture table includes a generic-watcher row,
  ``cognitive-sleep`` is mentioned, Supported agents matrix exists,
  and the legacy v1 scoring formula has not reappeared.

## [0.4.1] - 2026-08-09

### Patch

- **CLI dispatch hardened against common `--help` crashes**: ``ingest --help``
  no longer raises ``ValueError: unknown source: '--help'``;
  ``serve --help`` no longer raises ``ModuleNotFoundError: No module named
  'fastapi'`` when the optional ``[serve]`` extra is not installed
  (it is now a metadata-only probe and exits 0 with a one-liner help).
  ``hook --help`` now exits 0 (was 2). Three dispatcher-level regressions
  caught by the install smoke suite on the published 0.4.0 wheel.
- **CLI `--version` / `-V` flags**: the long-missing flag family is now
  wired up. ``loop-memory --version``, ``loop-memory -V``, and
  ``loop-memory version`` all print ``loop-memory <installed-version>``
  using ``importlib.metadata``, so the answer reflects whatever wheel
  the user actually has installed (including editable installs).
- **CLI ``COMMAND_HELP`` table**: every registered subcommand has a
  static one-line usage in the dispatcher; ``<subcommand> --help``
  exits 0 with that line and never invokes the handler — so adding a
  new command without help text fails CI.

Pinned by the 10 cases in ``tests/test_cli_version.py`` (4 cases for
``--version`` / ``-V`` / ``version`` plus 6 cases for per-subcommand
``--help`` dispatch).
- **GitHub ``About`` description**: rewritten to lead with the
  ``agent loop`` / ``agent-agnostic`` framing so the project surfaces
  for searches like ``agent loop memory``. README headline and the
  ``serve/static/index.html`` meta description updated to match. Pinned
  by 2 new regression cases in ``tests/test_repo_framing.py``.


## [0.4.0] - 2026-08-09

### Weekly research update (2026-08-01)
- **OpenAI base URL env-var fallback**: ``OpenAICompatProvider`` now
  reads ``OPENAI_BASE_URL`` (and the legacy ``OPENAI_API_BASE``) when
  the constructor argument is empty, so a self-hosted OpenAI-
  compatible proxy (vLLM, LM Studio, llama.cpp server, OpenRouter)
  works without ``--base-url`` on the CLI. Mirrors the official
  OpenAI SDK env-var name and the convention every other
  OpenAI-compatible provider in the Mem0 / LiteLLM ecosystem now
  uses (see `mem0ai/mem0#6322`). Explicit constructor argument
  still wins, so every existing call site and test is unchanged.
  Pinned by four new cases in
  ``tests/test_llm_providers.py::OpenAICompatTests``.
- **Pre-push secret scanner drift fix**: ``scripts/scan_secrets.py``
  was missing two patterns the in-process redaction layer
  (``loop_memory/privacy/redact.py``) has shipped for a while — JWT
  (``eyJ…eyJ…{sig}``) and ``Authorization: Bearer …``. The local
  pre-push gate can now be silently no less strict than the runtime
  redactor. Pinned by
  ``tests/scripts/test_scan_secrets.py`` (pattern catalogue,
  placeholder filter, end-to-end scan).
- **Ecosystem research report**: ``docs/research/2026-08-01.md``
  documents the adopt / defer / reject decisions from the
  2026-07-25 → 2026-08-01 agent-memory survey. Mem0 PRs #6322,
  #6700, #6701, #6703, #6704, #6705, #5980-#5988, #4878 reviewed.
  OpenMemory PRs #191, #194 reviewed. Graphiti v0.29.3 reviewed.
  Cognee v1.4.0 / v1.4.1 reviewed. Letta and langchain-ai/langmem
  had no material code activity in the window. See report for
  primary-source URLs and per-item rationale.

### Wiki preview modal (2026-07-31)
- **Knowledge preview popup**: clicking the card title (or the new
  preview button) opens a read-only modal overlay with the page's
  full title, slug, importance, scope chips, summary, tag list,
  body bullets, source-memory chips, and "Updated / Created" meta.
  Footer offers Copy-body (Markdown context), Edit, Delete, Close;
  Esc / × / backdrop click all close the modal cleanly. Supersedes
  the legacy inline `<pre class="wc-body">` expansion. Pinned by
  ``tests-js/test_wiki_preview.test.mjs``.
- **Wiki white-screen regression**: exposed the `visible` computed
  value from `setup()` so the template can safely evaluate
  `visible.length`, and removed raw template-literal backticks from
  the embedded HTML comment. The watcher active-session endpoint also
  restores its missing `Path` import, eliminating the four sidebar
  500 responses seen during startup. Pinned by the preview-render and
  admin-ingest route regression suites.
- **Long preview scrolling**: the preview frame now clips overflow
  while its body uses `min-height: 0` and an independent vertical
  scroll area. Header, scope chips, and footer remain visible, so
  long bodies can always reach their lower tags, evidence, and meta.
- **Import popover alignment**: source rows now stretch to the same
  width and use stable checkbox, icon, name, path, and status columns.
  Active-session cards also share one left edge and width instead of
  shifting horizontally with each source label.
- **Stats database display**: the top-bar statistics popover now shows
  the database filename and a compact home-relative directory on two
  aligned lines instead of wrapping a truncated absolute path.
- **Evolution evidence recovery**: Stage 4 now sends real memory IDs
  with every cluster summary and validates model citations. If a model
  omits them, topic matching recovers the source evidence before scope
  classification, preventing Claude knowledge from silently falling
  back to the Codex scope.
- **Dashboard refresh timestamp**: the live Insights header now shows
  the complete local refresh date and time as
  `YYYY-MM-DD · HH:mm:ss`, with tabular digits to prevent layout shift.

### Distillation & i18n (2026-07-30)
- **Wiki prompt localisation**: a new `loop_memory/wiki/prompts.py`
  module replaces the legacy English-only `_WIKI_SYSTEM` /
  `WIKI_SYSTEM_PROMPT` constants with locale-aware variants. Stage-4
  synthesis now reads ``config["lang"]`` (default ``zh``) and ships a
  Chinese prompt that explicitly demands `简体中文` output, an English
  prompt with an `OUTPUT LANGUAGE: ENGLISH` directive, and a Japanese
  fallback. ``EvolutionConsolidator._stage4_wiki_synthesis`` and the
  legacy ``LLMConsolidator._synth_wiki_pages`` both honour the
  locale. Pinned by ``tests/test_wiki_prompts.py``.
- **Length-floor enforcement**: the wiki-synthesis prompts now
  contract at least ``MIN_BULLETS_PER_PAGE = 6`` bullets and
  ``MIN_BODY_CHARS = 600`` characters of body. When the LLM ships a
  thinner page anyway, Stage 4 sends a locale-aware expansion
  retry (``expansion_prompt(lang)``) and merges the returned bullets
  into the existing page so knowledge stays cumulative. Worst-case
  LLM budget per page is capped at
  ``MAX_WIKI_PROMPTS_PER_PAGE = 2`` calls.
- **i18n hydration flicker fix**: the index route used to HTML-escape
  the inline ``<script type="application/json">`` payloads (turning
  `"` into ``&quot;``). The browser passes those bytes through
  verbatim — HTML entities are NOT decoded inside `<script>` blocks
  — and ``JSON.parse`` fails silently, so ``store.js`` rendered the
  English fallback string on the first paint and only flipped to
  Chinese once the network fetch in ``onMounted`` completed. The
  route now injects the JSON strings verbatim, only neutralising
  the literal ``</script>`` byte sequence. Pinned by
  ``tests/test_serve_app.py::IndexInlineI18nTests`` (Python side)
  and ``tests-js/test_i18n_inline.test.mjs`` (Node side).

### Security & hardening (audit 2026-07-25)
- **Wiki scope auto-classification**: new and newly-distilled pages now run a
  local explainable security classifier. Universal security best practices
  can be promoted to `global`; personal, project-specific, and other pages
  default to their evidence client. Explicit scopes and existing pages remain
  authoritative. Decisions are persisted in `auto_classification`, with
  `POST /api/wiki/classify`, `GET /api/wiki/{id}/classification-history`, and
  `GET/PUT /api/admin/wiki/scope` for preview, audit, and configuration.
- **H1**: `POST /api/admin/ingest` was shadowed by an orphan decorator
  pinned to `ingest_config_get`, so the manual ingest button in the
  UI silently returned the watcher-cadence JSON. Fixed and pinned by
  `tests/test_admin_ingest_route.py`.
- **M1**: replaced the regex-based `sanitizeHtml` in the SPA with a
  DOMParser + tag/attribute allowlist + URL-scheme scrubber
  (`serve/static/js/lib/sanitize.js`). Defeats `javascript:` variants
  with HTML-entity encoding, mixed case, embedded tabs / newlines, and
  vbscript:/file: schemes. Bypass suite in `tests-js/test_sanitize.test.mjs`
  covers 15 negative cases + 8 positive.
- **M2**: `wiki_export` and `wiki_page_export` now run titles / summaries
  through `_export_safe_segment` so a malicious `Title\n## Pwned` cannot
  inject a second heading into the exported markdown (which would corrupt
  imports and feed future wiki-preview XSS sinks).
- **M3**: the API key fingerprint (last-4 + 6-char sha1) is no longer
  persisted to the `settings` table; it's a response-only field. The
  persistent 36-bit brute-force target is gone.
- **M4**: `DELETE /api/admin/auth/token` now *rotates* to a fresh token
  instead of removing it, so the server can never silently return to
  the "no auth required" state once a token has been issued.
- **Latent bug fix**: `auth_middleware` had `from … import _J` (JSONResponse)
  inside a conditional branch, hitting `UnboundLocalError` on the second
  return path. Hoisted to the function top.
- **O7**: `wiki_import` now caps body size at 5 MB (markdown) and 5000 pages
  per request (json). Both return 413.
- **O9**: `loop-memory serve --host` non-loopback binds now print a
  multi-line security warning listing the things that become network-reachable.
- **O11**: new `GET /api/memories/page?before_id=&after_id=&limit=` route
  with stable cursor pagination, so the UI can load 100k-row memory
  stores without fetching 100k rows in one request. Unknown cursor → 404.
- **O13**: `wiki_import` markdown input now strips UTF-8 BOM, normalises
  CRLF → LF, and JSON entries strip BOM from titles so a Windows-pasted
  document round-trips cleanly.
- **H4**: the security regex bundle in `loop_memory/wiki/classifier.py`
  shipped without \b word boundaries, so a page containing the
  substrings rce (inside "source"/"requirement"/"requires"),
  ssrf, xss, secret, token, password, credential,
  hash, etc. — used in non-security English like "source of truth"
  or "hash map" — was promoted to security-rule and, when paired
  with a universal keyword like "must", crossed the auto-global
  threshold. Patterns are now bounded (with plural-aware
  \bsecrets?\b etc.) and the loose \bhash\b pattern was
  tightened to specific hash algorithms (SHA-1/256/512, MD5, HMAC,
  bcrypt, argon2, PBKDF2). New regression test
  `test_english_substring_false_positives_are_not_security` pins
  the fix.
- **H5**: 13 of the 15 legacy scope='global' wiki pages (project
  notes, decision logs, domain info, bug reminders) had been carried
  over from SCHEMA_VERSION<=7 with auto_classification=NULL and
  therefore skipped the new per-source classifier. New module
  `loop_memory/wiki/backfill.py` (and CLI `loop-memory
  wiki-reclassify-legacy` plus admin POST
  `/api/admin/wiki/reclassify-legacy`) re-runs the classifier on
  legacy rows, downgrades non-universal-security pages to per-source
  scope, and preserves the original global state in
  `auto_classification.history` so the audit trail keeps the
  `legacy-explicit → legacy-backfill` decision pair. Test suite
  pins down-grade + idempotency + CLI registration. Live DB now has
  46 codex + 2 global (only the genuine security best-practice
  rows). Three regression tests added.
- **H3**: `serve/routes/sessions.py` referenced `_session_to_dict` without
  importing it after the O1 refactor split routes out of `serve/app.py`. The
  Sidebar therefore saw a blank list (the endpoint returned 500) even when
  the store had dozens of records. The helper now re-exports through
  `routes/_shared.py` alongside `_memory_to_dict` / `_split_think`, and a
  new regression test pins the contract. `serve/routes/system.py` had the
  same class of bug for `DEFAULT_DB`; both files now import what they use.
  Net: 12 public read endpoints exercised against an in-memory store now
  return 200 instead of 5xx.
- **H2**: `_is_public_path` in the auth middleware folded `/static/` and
  `/api/memories/{id}` into a single branch returning False, so a token
  configured after first boot immediately returned 401 on every JS / CSS
  asset and the entire UI rendered as a blank page. Static assets are now
  always public; the comment in the original code ("GET
  /api/memories/{id} is not public") only ever applied to memories. New
  test `SecurityHeadersTests.test_static_paths_remain_public_when_auth_enabled`
  pins the contract.
- **M4 test** exposed the latent UnboundLocalError: `from … import …` inside
  a branch binds the name as implicit-local for the whole function, so
  any second reference fails before the branch ever runs.

### Settings drawer — UX pass
- **Security section** now ships a clear "Enabled / Disabled" status line plus a
  one-line hint explaining what a bearer token does on this machine, instead
  of leaking the raw i18n key when the translation was missing.
- **Processing toggles** (filter / re-score / distil / dry-run) and the
  redaction switches (`Enable redaction`, `Process <private>...</private>`)
  use a unified card style: checkbox + title on the first row, description on
  the second row, description text aligned with the card's left edge.
- **Storage & compaction** card pairs the interval input with a compact
  "Last compressed" status card of matching height so the two read as one
  row.
- **Manual actions** section explains the difference between `Run now` (writes)
  and `Preview` (dry-run) inline.
- All new strings are localised in `loop_memory/serve/static/i18n/{en,zh}.json`
  so the English and Chinese drawers stay in lockstep.
- Docs: new `docs/settings.md` is the canonical reference for every drawer
  control; `docs/auto-capture.md` now lists the real launchd labels
  (`com.loopmemory.codex`, `com.loopmemory.claude`, `com.loopmemory.openclaw`)
  and the `kickstart -k` / log commands for the Claude watcher.

### Visual layout regression fix
Restored the pre-`security-fix` visual layout of the Dashboard, LLM audit,
Settings subsections, and the four top-level tabs (timeline / dashboard /
 wiki / graph). The four `<button role="tab">` controls still keep
accessibility and keyboard activation, but no longer inherit the browser's
default button border. The security, CSP, named-export, and async-component
fixes from the merge are preserved.

### Universal Agent Memory v7 — graph, cognitive, MEMORY.md, multi-tenant SDK
Closes the four gaps the article《LangChain、AgentScope、Mem0 深度横评：谁才是 Agent 的真正记忆系统？》called out against Mem0.

- **Graph memory + 3D adaptive scoring**
  - new jobs.graph.upsert_semantic_edge(src, dst, kind, weight, evidence_id) — Mem0-style high-signal relations
  - jobs.graph.graph_boost + jobs.graph.adaptive_score wired into recall_hybrid(adaptive=True)
  - jobs.graph.subgraph_for(query) returns nodes / edges / 1-hop neighbours + backing memory ids
  - new entity_mentions table maintained by MemoryStore.rebuild_entity_mentions()
- **Cognitive sleep** (jobs.cognitive.cognitive_sleep)
  - heuristic sweep: stale / low_value / merge (with short-text containment) / contradict
  - every decision lands in cognitive_audit for replay / revert
  - apply=True actually deletes; False only lists suggestions
- **MEMORY.md white-box export** (export.memory_md.export_bundle / import_bundle / fork_snapshot)
  - directory layout: MEMORY.md + pages/*.md + memories.jsonl + graph.json + sessions.json + meta.json + INDEX.md
  - git init works for versioning; loop-memory fork --branch-tag v1.0 is a release tag
- **Multi-tenant SDK** (MemoryClient.for_user(uid) / for_agent(aid))
  - MemoryNamespace proxies the 4 core verbs + graph / cognitive / export
  - HTTP backend is zero-dep (urllib stdlib)
- **HTTP (/api/v1/*)**: graph/edges, graph/subgraph, graph/rebuild, cognitive/sleep, cognitive/audit, cognitive/audit/revert, export, import, fork, wiki/versions
- **MCP (loop-memory mcp)**: new tools remember_edge, subgraph, cognitive_sleep, audit
- **CLI**: loop-memory cognitive-sleep | audit | export | export-bundle | import | fork | graph-edge | subgraph | graph-rebuild; `export --out/--q` remains backward compatible
- **Schema v7**: new tables wiki_versions, cognitive_audit, auth_tokens. SCHEMA_VERSION 6 to 7. Migration is ALTER TABLE + CREATE INDEX IF NOT EXISTS, no-op on existing DBs
- **Tests**: v7 coverage now includes the CLI compatibility suite; total 315 tests pass
- **Docs**: docs/universal-agent-memory.md is the v7 canonical doc


### Universal Agent Memory — SDK + `/api/v1/memories` + MCP write tools
- **Identity columns on `memories`**: `agent_id`, `user_id`, `external_id`,
  plus a `UNIQUE (agent_id, user_id, external_id)` index so re-pushing
  the same external triple updates the row in place. `ALTER TABLE`
  migration in `_init_schema`; `SCHEMA_VERSION` bumps from `"5"` to `"6"`.
  Existing rows are treated as "global" (NULL on all three) and stay
  visible to every Agent.
- **Python SDK (`loop_memory/sdk.py`)**: protocol-agnostic
  `MemoryClient` with two backends — in-process (wraps a
  `MemoryStore` directly) and HTTP (zero-dep, stdlib only). 4-verb
  contract: `remember`, `recall`, `feedback`, `forget`, plus
  `remember_batch` and `list` helpers. `Memory` and `RecallHit`
  dataclasses are JSON-serialisable so an Agent can pass them
  straight to an LLM prompt.
- **`/api/v1/memories` surface**: `POST` (idempotent), `POST:batch`,
  `GET` (filtered list), `GET /api/v1/recall` (hybrid recall with
  optional `agent_id` / `user_id` namespace filter),
  `POST /api/v1/memories/{id}/feedback`,
  `POST /api/v1/memories/feedback` (by external triple), and two
  `DELETE` variants. All routes show up in `/openapi.json`.
- **MCP write tools**: `remember`, `forget`, `feedback` join the
  existing read-only `recall` / `list_wiki` / `get_wiki` /
  `recent_memories` / `wiki_summary`. Stamps every call with
  `LOOP_MEMORY_AGENT_ID` / `LOOP_MEMORY_USER_ID` env when set, so
  any MCP-aware client gets a stable identity without per-call
  config.
- **New tests**: `tests/test_agent_memory_sdk.py` (in-process SDK
  + HTTP backend wiring), `tests/test_agent_memory_api.py`
  (FastAPI round-trip), and `McpWriteToolTests` in
  `tests/test_mcp.py` cover the write surface end-to-end.
- **Docs**: `docs/agent-memory-api.md` is the canonical design
  doc; `docs/api.md` lists the new routes in the write-surface
  table.


### Distillation policy v2 — completeness over compactness
- **Stage 3 (`_CLUSTER_SYSTEM`) and Stage 4 (`_WIKI_SYSTEM`) prompts no
  longer hard-cap title / summary / body / distill lengths.** The previous
  `<= 60 / 180 / 200 chars` and `3-8 bullets` limits were truncating
  distillates mid-fact. The new prompt explicitly tells the LLM that
  "losing a fact is much worse than a longer page" and to surface every
  decision, number, name, constraint, error, and workaround in at least
  one bullet.
- **Default token budget raised**: `max_text_chars` 1200 → 4000,
  `max_output_tokens` 800 → 4096, validator ceiling 4096 → 8192. Per-call
  cap on stage 3 distillation raised from 900 → 4096 tokens; legacy
  consolidator call sites raised from 800 → 4096.
- **Wiki card rendering**: `bulletsOf()` no longer slices the first 6
  bullets; the card now shows every atomic bullet the LLM produced so
  freshly-distilled pages no longer look truncated in the grid. The
  dead `bodyPreview()` helper was removed.

### Docs (open-source release prep)
- `CONTRIBUTING.md` rewritten: pytest instead of unittest, accurate
  subpackage layout, secrets-storage guidance, the new LLM-provider
  registration procedure, and the distillation-policy "completeness
  over compactness" rule.
- New `docs/api.md`: canonical, hand-curated HTTP API reference
  covering every route the UI consumes (read + write surface).
- New `docs/providers.md`: built-in providers table, default models,
  base URLs, token-limit guidance, and the API-key storage story.
- `README.md` now links the docs in a single table so newcomers can
  find everything without grepping the repo.

### Hybrid recall: BM25 + semantic + entity RRF + temporal reasoning
- **FTS5 mirror of `memories` + `wiki_pages`** with the `trigram`
  tokenizer (SQLite ≥ 3.34, ships in the stdlib `sqlite3` module —
  no new deps). Trigram is the only tokenizer that handles
  substring search over CJK text without an external ICU build.
- **One-shot migration**: drops & rebuilds the FTS5 mirrors + sync
  triggers if the existing DB has the legacy `unicode61` tokenizer
  or the `content=''` clause (the latter blocks DELETE, which broke
  `delete_session` / `delete_memory`). Idempotent and self-tracking
  via `schema_meta`.
- **Hybrid recall** (`recall_hybrid`): BM25 (FTS5) + semantic
  (cosine of `embedding` blob) + entity-overlap, fused with
  Reciprocal Rank Fusion. `wiki_pages.scope` is honoured: pages
  whose scope doesn't include the calling source are filtered
  unless their scope is `global`. `/api/recall?mode=hybrid` is the
  default; `?mode=legacy` keeps the old LIKE path for benchmarking.
- **CJK-friendly query escaping**: `_escape_fts` emits trigrams for
  CJK runs (boundary trigrams only when the run is ≥ 5 chars), falls
  back to a parallel `LIKE` scan, and merges results so short Chinese
  queries (e.g. `项目` / `图表`) still hit.
- **Temporal reasoning** (Mem0 v3 insight, +27 pts on LongMemEval):
  `detect_temporal_intent` classifies the query as `current` /
  `past` / `future` / `any` from a small CJK + English lexicon;
  `temporal_score` returns a per-row multiplier in [0.5, 1.5]
  applied as a final rerank after RRF. Echoed in the response as
  `temporal_intent`, `temporal_confidence`, `_temporal_multiplier`.
- **Entity channel fix**: stored entity names are kind-prefixed
  (`concept:Codex`, `tag:auto`), but the bare token extracted from
  the query (`Codex`) used to miss them. Lookup now matches both
  the full prefixed name and the suffix; a one-shot substring
  backfill against existing memories added 2,623 `entity_mentions`
  on the live database.

### Tiered loading — L0 / L1 / L2 (OpenViking pattern)
- `recall_hybrid` and `/api/recall` take a `level` parameter
  (default `1`):
  - `0` — L0: titles + tags + preview; body and full text stripped.
  - `1` — L1: summary + body capped at 800 chars + full memory
    text. Default for the dashboard timeline.
  - `2` — L2: full body, full text. Used only after the UI explicitly
    expands a row.
- New drill-down endpoints `GET /api/memories/{mid}` (full text) and
  the existing `GET /api/wiki/{page_id}` (full body) cover L2.
- Measured on the live DB (10-page recall, query `Loop Memory
  system`): L0 ≈ 1,178 tokens, L1 ≈ 2,121, L2 ≈ 2,364 — about a 50 %
  payload drop at L0 vs L2.

### Per-client wiki scope
- New `wiki_pages.scope` column. Legacy rows retain their existing
  `'global'` value; auto-routed new pages use their evidence client unless
  the security classifier promotes them. `'codex'`,
  `'claude'`, `'hermes'`, `'openclaw'`, or any comma-combination
  like `'codex,claude'`. Pages outside the caller's scope are
  filtered during recall but pages with scope `'global'` are visible
  to every client.
- Web UI: a chip-row selector in the Wiki editor + a colour-coded
  scope pill on every wiki card + a scope dropdown in the Wiki
  toolbar to filter the list (`All / Global / Codex / Claude /
  Hermes / OpenClaw`).

### Dashboard
- L0/L1/L2 surface in the timeline and wiki cards.
- Memory and wiki payloads carry `_level`, `_temporal_multiplier`,
  `temporal_intent` for the dashboard to render.

### Internals
- `loop_memory/storage/retrieval.py` (new): `_escape_fts`,
  `bm25_search`, `fuse_rrf`, `detect_temporal_intent`,
  `temporal_score` — all pure-Python and dependency-free.
- Tests: 239 pass (`pytest tests/`).

## [0.3.0] — 2026-07-11

### Wiki fallback (v0.3.0)
- The 5-stage evolution consolidator's wiki step now falls back to a
  rule-based synthesizer when the configured LLM is unreachable or
  returns junk / 0 pages. The user always sees real wiki content
  after a run, even with a bad/missing API key.
- The rule-based synthesizer now produces meaningful slugs from
  the dominant `kind` + extracted topic words (e.g.
  `episode-outcome-i-see-one`, `fact-请立即生成a股早盘…`) instead of
  opaque `auto-cluster-<hash>` blobs, and records the actual
  evidence_ids so the dashboard drill-down can link back to
  the contributing memories.

### Pipeline evidence (v0.3.0)
- Stage 3 (distill) summaries now carry `evidence_ids`,
  `dominating_tag`, `kind`, and `avg_importance` so stage 4 has
  the metadata it needs to build rich wiki pages from them.


### UI fixes (v0.3.0)
- **Run progress strip is back**: it had been hidden by default
  (`data-hidden="true"` in HTML) so users only saw it during an
  active run, then lost track of when the next one was scheduled.
  Now visible by default below the topbar with the next-run time,
  and turns into a live "AI consolidating memories… N/M" bar with
  percentage during a run.
- **Score-distribution X-axis labels visible**: `0.0, 0.1, ... 0.9`
  were rendered at `y=h` and clipped by the SVG viewBox. Moved to
  `y=h-4` and bumped viewBox from 140→160 so labels fit.
- **Time-decay bucket labels visible**: `<1d, 1-7d, 7-30d, 30-90d,
  >90d` now render with the same fix.
- **Chart cards** now have a subtle accent-tinted background and a
  visible axis line so the data has a frame.
- **Chart label CSS**: `.bin-label` and `.bucket-label` had no rule
  before — now `10px monospace centered` so all axis text reads
  cleanly.


### UI polish (v0.3.0)
- Dashboard topbar: removed the bulky "Next AI run" banner. Status is now
  a compact pill (idle / running / error) next to the brand.
- KPI cards: subtle gradient surface + 3px accent stripe + visible sparklines.
- Memory data flow: redesigned as a clean horizontal pipeline with 5 evenly
  spaced stage nodes (no more hand-drawn curves). Particles always flow
  along the path.
- Wiki cards: snippet peek + evidence count chip + cleaner titles (when
  LLM is configured).
- Knowledge graph: default cap of 120 entities (was 400) so labels stay
  readable.
- Dashboard "Active Stage" card and topbar pill now show a red error
  state when the configured LLM is unreachable, so users notice the
  silent-failure problem.

### Fixed
- Evolution consolidator was using the wrong settings key
  (`store.get_setting("llm", ...)` instead of `"llm_consolidator"`),
  so even with a configured provider it was always falling back to
  the rule-based path. Now properly pulls the LLM config.
- Rule-based wiki titles: strip `User intent:` / `[cron:...]` /
  environment-context prefixes so titles read as real topics.


### Fixed
- Dashboard tab now initialises: 5 KPI cards, animated data flow, score
  distribution and decay charts populate on tab open. Previously the tab
  switched but `initDashboard()` was missing — so all cards showed "…" forever.
- Flow-canvas action buttons (⚡ Run evolution / Rescore / Refresh) are now wired.
- Switching away from the Dashboard tab stops the polling loop to save CPU.

### Added
- `POST /api/admin/consolidate-now` — trigger the configured scheduler on demand.
- `GET /api/wiki/export` — dump all distilled wiki pages as one markdown string.
- `GET /api/wiki/{id}/export` — single-page context-block export.
- `POST /api/wiki/ask?q=...` — keyword-recall over wiki pages with paste-ready context.
- New CLI: `loop-memory consolidate-now`, `loop-memory export`, `loop-memory ask`.
- Dashboard **⚡ Run now** button next to **AI Run** — calls the scheduler.
- Wiki tab **⇩ Export**, **🔎 Ask**, **ⓘ How to use** toolbar buttons.
- Per-card **⎘** copy button — copies a wiki page as context for any LLM client.
- "How to use distilled knowledge" modal with the three delivery patterns.

### Fixed
- Dashboard score/distill/wiki drill-downs now include real `evidence_ids`
  (so clicking a stage shows the actual memories and wiki pages touched).
- Pipeline `ingest` stage now records its evidence list.

# Changelog

All notable changes to Loop Memory will be documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- **LLM-driven consolidator** with a settings drawer in the UI. The
  loop_memory store can now be tidied up by an LLM (OpenAI / Anthropic /
  Ollama / any OpenAI-compatible HTTP endpoint) on a schedule or in
  real time after each ingest.
- New `settings` and `consolidation_runs` tables; bump schema to v3.
- New `loop_memory.llm.providers` module: `OpenAICompatProvider`,
  `AnthropicProvider`, `OllamaProvider`, and a zero-dependency
  `RuleBasedProvider` fallback (used when no LLM is configured).
- `LLMConsolidator` (`loop_memory.jobs.llm_consolidate`) — runs a
  three-pass pipeline over memories: rule-based pre-filter, LLM
  re-scoring, and LLM-driven distillation / merge.
- `ConsolidatorScheduler` (`loop_memory.jobs.scheduler`) — in-process
  thread that fires consolidations on `off / realtime / hourly /
  daily / weekly / interval` schedules. Hot-reloads when the user
  updates settings.
- New admin endpoints:
  - `GET  /api/admin/llm/providers` — list of supported providers
  - `GET  /api/admin/llm/config` / `PUT /api/admin/llm/config`
  - `POST /api/admin/llm/test` — smoke-test a provider
  - `GET  /api/admin/llm/status` — scheduler state
  - `GET  /api/admin/llm/runs` — last 20 run records
  - `POST /api/admin/llm/run` — run a pass right now (with `dry_run`)
  - `POST /api/admin/llm/schedule` — quick-toggle the schedule
- New "Settings" + "AI Consolidate" buttons in the header.
- LLM call responses are cached for 5 minutes (batch hash + provider
  model + temperature) so manual reruns don't burn duplicate tokens.
- 19 new unit tests covering noise heuristics, JSON extraction, the
  full provider config pipeline, and the end-to-end consolidator.
- **Auto-feedback into every LLM client** (Codex / Claude Code /
  Hermes / OpenClaw) via three zero-dep CLI commands:
  - `loop-memory install-hooks` — auto-writes MCP + SessionStart
    hook configs into `~/.codex/config.toml`,
    `~/.claude/{mcp.json,settings.json}` and `~/.hermes/mcp.json`.
    Idempotent TOML/JSON upsert, never duplicates.
  - `loop-memory inject [query]` — emits a `# Long-term memory
    context` markdown block (distilled wiki + recent relevant
    memories) for SessionStart hooks.
  - `loop-memory mcp` — stdio JSON-RPC 2.0 MCP server with five
    tools: `recall`, `list_wiki`, `get_wiki`, `recent_memories`,
    `wiki_summary`. Launched per-client, no third-party deps.
- 15 new tests covering the MCP server dispatch, install-hooks
  idempotency, and the inject output format.
- **Scoring v2** (`MemoryStore.score_components`) — score is now a
  weighted blend of importance + recency + usage + feedback instead
  of just importance × recency. Usage is `log1p(recall_count) /
  log1p(100)` weighted by recency of last recall; feedback is
  `tanh((positive - negative) / 3)` and sticky (no time decay).
  `rescore_all` reuses the same formula across the whole DB.
- **New APIs**: `GET /api/memories/{id}/score`, `GET /api/pipeline/
  score-distribution`, `GET /api/pipeline/decay-stats`, `POST
  /api/admin/bump-recall?ids=...` (query-param shape so it works
  under FastAPI 0.139's stricter body validation).
- **Dashboard v2** — 5 KPI cards with live sparklines, an animated
  particle flow on the SVG pipeline, a real score-distribution
  histogram and a time-decay chart. Per-memory "why?" expands the
  score breakdown (importance / recency / usage / feedback). New
  ↻ button bumps recall_count from the UI.
- 11 new tests covering v2 score math, rescore_all idempotency,
  score-distribution shape, decay-bucket math (103 → 114).


- **OpenClaw / clawx real-format ingest** — the previous loader only
  accepted a flat `{role, content, ts}` JSONL shape, which is not what
  clawx writes. Rewrote `OpenClawLoader` to handle the actual session
  format (`type=session`, `type=message`, with `message.content` as
  an array of typed parts: text / thinking / toolCall / toolResult).
  Now picks up 99 real session jsonl files + 9 markdown daily logs
  from `~/.openclaw/agents/main/sessions` and
  `~/.openclaw/workspace/memory`, instead of zero.
- Companion files (`*.trajectory.jsonl`, `*.checkpoint.*.jsonl`,
  `*.trajectory-path.json`, `sessions.json`) are skipped to avoid
  double-counting.
- `discover()` now whitelists real session directories and skips
  vendor dirs (`node_modules`, `dist`, `build`, `.git`).
- 5 new tests covering parse / discover / markdown / vendor-skip /
  legacy-shape (98 → 103 tests).


- **Dashboard tab + 5-stage Evolution Consolidator**:
  - New tab with 4 KPI cards, animated data-flow of the pipeline,
    drill-down panel (click any node to see what flowed through), and
    per-memory 👍/👎 feedback buttons.
  - `EvolutionConsolidator` (`loop_memory.jobs.evolution`) replaces
    the old single-pass consolidator with: signal-aware scoring,
    semantic clustering, per-cluster LLM distillation, hierarchical
    wiki synthesis (preferences/decisions/projects/domain/feedback),
    and an evolution memo persisted across runs.
  - Schema bumped to v5: new `memory_signals` and `pipeline_runs`
    tables.
  - New endpoints:
    - `GET  /api/pipeline` — live dashboard data
    - `GET  /api/pipeline/{stage}/items` — drill-down
    - `POST /api/memories/{id}/feedback?value=up|down|reset`
    - `GET  /api/signals?kind=recall_count|positive|negative`
    - `POST /api/admin/evolution/run` — run the 5-stage pipeline
  - 5 new tests (98 → 103 once the next batch lands, currently 98
    passing).


## [0.2.0] — 2026-07-10

### Added
- **SQLite-backed `MemoryStore`** — sessions + memories tables, WAL,
  full-text and embedding search, configurable retention.
- **Auto-ingest** for `codex`, `claude`, `hermes` local transcripts.
- **Time-weighted scoring** — `score = 0.35 · importance + 0.65 · ½^(age / half_life)`,
  surfaced as a `score` column and a UI percentage.
- **Background consolidation job** — single `Consolidator` that rescores,
  GCs TTL-expired memories, and merges cosine-near-duplicate ones.
- **Filesystem watcher** (`loop-memory hook`) — auto-imports new transcripts
  as soon as the producing tool finishes writing them.
- **Local web UI** (FastAPI + uvicorn) at `loop-memory serve --port 7676`.
  Timeline / search / source filter / time range / min-score filter /
  one-click ingest/consolidate/rescore.
- `loop-memory ingest codex|claude|hermes [path]` CLI command.
- 26 unit tests covering the core loop, storage, ingest, reflection,
  vector store, scoring and web API surface.

## [0.1.0] — 2026-07-10

### Added
- Initial public release.
- `Retrieve → Generate → Reflect → Store` loop engine.
- Four-tier memory: `ShortTermMemory`, `LongTermMemory`, `EpisodicMemory`, `ProceduralMemory`.
- Zero-dependency defaults: `EchoLLM`, `HashingEmbedder`, `IdentityEmbedder`.
- Optional `OpenAIClient` adapter behind the `openai` extra.
- Tiny CLI (`loop-memory chat`).

### Fixed (this session)
- **Dashboard tab empty data regression**: `Dashboard.refresh()` was
  calling a non-existent `/api/signals` endpoint, which made the
  `Promise.all` reject and aborted the whole refresh. Added the
  backend endpoint, and made the JS tolerate both array and
  `{items:[]}` response shapes.
- **Settings drawer: API key chip showed "saved —" placeholder** when
  the key was set via the secrets file directly (not via the
  `PUT /config` endpoint). The endpoint now derives `fingerprint` and
  `saved_at` from the on-disk secret + file mtime, so the chip always
  shows real metadata.
- **Dark mode `<select>` dropdowns** rendered with native white
  popups on Chromium. Added explicit dark `option` background +
  forced `color-scheme: dark` for selects in dark theme.

### Added (this session)
- **`GET /api/sessions/counts`** — per-source session/turn counts.
- **Sidebar source filter** now shows live session counts next to
  each option (e.g. `codex · 21`, `openclaw · 107`) so users can
  see at a glance which sources have data.

### v0.3.1 — recall + onboarding

#### Recall is now unified across memories + wiki + entities

The previous `loop-memory recall`, `loop-memory ask` and
`loop-memory inject` (SessionStart) all used a naive `text LIKE %q%`
search that:

* missed anything not literally present in the stored text,
* did **not** match Chinese / Japanese / Korean (CJK) tokens at all
  (`LIKE '%知识图谱%'` requires the substring to exist),
* never searched wiki pages or entities.

In v0.3.1 the new `store.recall()` runs a single ranked pipeline
across all three:

1. Tokenises the query into English words **and CJK bi-grams** (so
   `知识图谱` → `[知识, 识图, 图谱, 知识图, 识图谱]`).
2. Searches `memories.text`, `memories.tags`, `wiki_pages.title/body/
   summary/tags`, and `entities.name` with OR'd LIKE clauses.
3. Scores by token hits × importance × recency × usage signal.
4. Returns ranked lists `{memories, wiki, entities, tokens}`.
5. Bumps `memory_signals.recall_count` on surfaced memories so the
   dashboard's "Most recalled" widget stays accurate.

All four surfaces now use it:

* `loop-memory recall "..."` → ranked wiki + memories + entities
* `loop-memory ask "..."` → paste-ready context block for any LLM
* `loop-memory inject [query]` → SessionStart hook. With a query arg
  (the user's first message) it returns the most relevant wiki +
  memories for that query. Without a query it surfaces the user's
  top preference facts first, then the highest-importance wiki
  pages.
* MCP `recall` tool → returns all three ranked lists, with the
  wiki pages rendered as a distilled-knowledge section.

#### `/api/recall` + Timeline pane

* New `GET /api/recall?query=...&limit=N&include=memories,wiki,entities`
  endpoint on the web server.
* The Timeline pane's search box now uses `/api/recall` when the
  user types a query, and renders a "📚 Wiki" + "🔗 Entities" ribbon
  above the matched memories (chips click through to the Wiki tab).

#### Lower the open-source onboarding barrier

Three new CLI commands + one web UI panel:

* `loop-memory doctor` — green/red diagnostic screen. Surfaces
  what's installed, what's wired, what's broken, and gives
  copy-pasteable fix commands for every red dot.
* `loop-memory status` — concise one-screen summary.
* `loop-memory openclaw-setup` — installs a launchd plist that
  watches `~/.openclaw/agents/main/sessions` (clawx) **and**
  `~/.openclaw/workspace/memory` (daily logs) and auto-ingests
  finished transcripts.

The web UI kebab menu (⋮) now has a "🔍 Run doctor" item
(shortcut ⌘D) that opens a modal with the same diagnostic
information, rendered with green/yellow/red dots and inline fix
commands.

#### Misc fixes

* `loop-memory hook` now accepts multiple `--watch <path>` flags so
  a single watcher can cover multiple directories (used by
  `openclaw-setup` to cover both clawx transcripts and daily logs).
* `DEFAULT_DB` import-time snapshot bug fixed: CLI commands now use
  `default_db_path()` so tests (and embedded hosts) can change
  `$LOOP_MEMORY_DB` mid-process and have the next call see the new
  path. Resolves the long-standing `test_inject_emits_wiki_block`
  and `test_cli_ask_prints_block` flakes.
