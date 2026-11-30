# Security Policy

## Supported versions

| Version | Supported        |
| ------- | ---------------- |
| 0.1.x   | :white_check_mark: |

## What Loop Memory already defends

Loop Memory is local-first, and the layers below are in place before
you report anything:

| Layer | Where | What it does |
| --- | --- | --- |
| Content redaction | `loop_memory/privacy/` | API keys, tokens, private keys, JWTs and high-entropy blobs are redacted **before** a row is written; `<private>…</private>` spans are stripped |
| Secret storage | `loop_memory/security/secrets.py` | provider API keys live in `~/.loop_memory/secrets.json` (mode `0600`), never in the SQLite `settings` table |
| Server auth | `loop-memory serve` | `Authorization: Bearer <token>` on every non-public route, compared with `compare_digest`; the token is stored hashed |
| CSRF / CSP | `loop-memory serve` | Origin-bound CSRF check on every state-changing request, CSP `deny-all` on the UI, markdown sanitisation before render |
| Path safety | `loop_memory/storage/` | the export / snapshot endpoints refuse paths that point at the live store, a system directory, or a sensitive dotfile |
| Audit | `loop_memory/storage/sqlite_store.py` | 12 SQLite triggers make the audit log impossible to skip, even for a raw `sqlite3` writer |
| **Transport** | **`loop_memory/security/transport.py`** | **since 0.4.21: the SDK refuses to send memory data — or the bearer token — over plaintext `http://` to a non-loopback host, refuses URLs with embedded credentials, and refuses redirects that downgrade the scheme or would replay the `Authorization` header** |
| Server exposure | `loop-memory doctor` | `plaintext_exposure` warns when the API is bound to a non-loopback interface and therefore reachable from the network over cleartext |
| **Namespace isolation** | **`loop_memory/storage/sqlite_store.py`** | **since 0.4.22: the agent / user namespace predicate is applied inside the SQL of every retrieval channel, so a scoped caller cannot read another namespace's rows and a foreign namespace cannot consume the caller's result budget** |
| **Namespace isolation on writes** | **`loop_memory/storage/sqlite_store.py`** | **since 0.4.23: a write may only touch rows of its own namespace. The `external_id` re-route, the content-hash dedup and the subject-key supersession all match `(agent_id, user_id)` exactly (null-safe `IS`), so an agent-scoped write can no longer supersede a global row of the same slot, nor collapse onto a global row with the same text and overwrite it. The global namespace `(NULL, NULL)` is a namespace like any other** |
| **Host guard** | **`loop_memory/security/hostguard.py`** | **since 0.4.24: a request is answered only when its `Host` header names this machine — the loopback addresses, the host's own names, or a name the operator added explicitly. A remote website that rebinds its domain to `127.0.0.1` sends `Host:` and `Origin:` that the CSRF guard reads as same-origin, so the request is refused with `403` before it reaches any route** |

The transport layer is documented in
[`docs/transport-security.md`](docs/transport-security.md); the
`allow_insecure=True` escape hatch (for a private tunnel or a VPN'd
LAN) is explicit and warns on every use.

The namespace layer is documented in
[`docs/namespace-isolation.md`](docs/namespace-isolation.md). A memory
written without an `agent_id` / `user_id` is **global** and visible to
every caller by design — the ingest pipeline, the consolidator and the
dream job all write global rows. A memory that *names* a namespace is
visible only inside it.

Since 0.4.23 the same rule governs **writes**: a write may only touch
rows of its own namespace, so an agent can no longer overwrite shared
global knowledge by writing a row that happens to carry the same
text, nor take over a global logical slot by pushing a new value into
it. Before that release the namespace predicate on the write path had
a second branch that also matched the global rows for every caller
that had an agent but no user.

Since 0.4.24 the **spelling** of a namespace means the same thing on
every surface: an *absent* `agent_id` means the caller's own session
namespace, and an *explicitly empty* one (`""`) means the global
namespace — on the SDK store client, the SDK HTTP client, the REST
routes and the MCP tools alike. Before that release the empty string
was stored as a literal namespace name on three of those surfaces (a
row nobody could reach) and fell back to the session's private
namespace on the fourth, so the documented "write a shared memory"
escape hatch did the opposite of what it said. The global namespace
can now also be addressed by `external_id`, which it could not be
before.

## DNS rebinding (0.4.24)

`loop-memory serve` binds to `127.0.0.1`. That is a *network* boundary,
not a *browser* one: a remote website can make the browser send a
request to the loopback interface on the user's behalf.

**The attack.** An attacker registers `evil.example.com` and points it
at `127.0.0.1`. When the victim's browser loads the page, the request
carries

```
Host: evil.example.com:7767
Origin: http://evil.example.com:7767
```

Loop Memory's CSRF guard compared `Origin` with `Host`. Both headers
come from the client, and here they agree — so the guard read the
request as same-origin and let it through. The read leg was the
damaging one: the CSRF guard only ever ran on state-changing methods,
and `GET /api/memories` is a **public** path, so a rebound `GET`
returned the whole store — *even with a bearer token configured*, and
even though `GET /api/memories` is not a state-changing request.

**The fix.** A host guard, enforced by the outermost middleware before
any route, static asset or CSRF check runs. A request is answered only
when its `Host` names this machine: `localhost` / `*.localhost`, the
loopback and unspecified addresses, the host's own names (hostname,
short name, FQDN and the addresses `getaddrinfo()` reports for them),
or a name the operator added to `loop_memory_allowed_hosts`. Any other
name — in particular **any public domain name** — is refused with
`403` before it reaches the application. The operator's allow-list is
managed with `GET` / `PUT` / `DELETE /api/admin/allowed-hosts` and
reported by `loop-memory doctor` as the `host_guard` check.

**Residual risk.**

* A request under an unknown **single-label** host name (no dot) is
  accepted from a non-browser client — a command-line tool may
  legitimately use a short name — and refused from a browser (a request
  carrying `Sec-Fetch-*`).
* A **local mDNS** name of *this* machine is accepted; a local mDNS
  name of another machine on the LAN is refused, which is the intended
  shape, but a name that resolves to `127.0.0.1` through a local
  resolver is treated as the machine's own.
* An attacker who can also poison the resolver for this machine's own
  short name is out of scope — at that point the local resolver is
  already broken.
* The guard is a **host** check, not an **origin** check: a page
  served from `http://127.0.0.1:7767` itself is still same-origin and
  is not blocked. It is not a defence against a stored-XSS in the
  dashboard; it is a defence against a *remote* site driving the local
  API.

## Reporting a vulnerability

Please **do not** file a public issue for security problems. Open a
private GitHub Security Advisory instead, or email the maintainer
listed on the repository's main page.

We aim to acknowledge new reports within 72 hours and to ship a fix
or mitigation within 14 days for issues rated High or Critical.
