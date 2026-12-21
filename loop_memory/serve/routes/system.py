"""Route group: system.

Read-only system diagnostics + bootstrap endpoints (index, stats, diag, install-hooks, source-health, llm-audit, write-guard, signals, pipeline*, recall).

All routes were extracted from ``serve/app.py`` as part of the O1
refactor to keep the central ``create_app`` small. Each block lives
inside ``register(app, store, scheduler=None)`` so closures over the
three captured variables work unchanged from the original layout.
"""
from __future__ import annotations

from typing import Any, Optional
from pathlib import Path

import re
import time
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.responses import FileResponse
from ...serve.handlers import pipeline_stage_items
from ...serve.handlers import pipeline_dashboard
from ...cli._common import DEFAULT_DB
from ...security.redaction import redact_path

from ...storage.sqlite_store import MemoryStore
from ._shared import _memory_to_dict, _export_safe_segment


def register(app: FastAPI, store: MemoryStore, scheduler: Optional[Any] = None,
               static_dir: Path | None = None) -> None:
    """Mount every route in this bucket onto ``app``.

    ``store`` and ``scheduler`` are captured in the route closures so
    the function bodies stay byte-identical to the pre-split layout.
    ``static_dir`` is the directory containing index.html + i18n JSONs.
    Falls back to ``../static`` next to ``routes/`` if not provided.
    """
    if static_dir is None:
        static_dir = Path(__file__).parent.parent / "static"

    def _redact_path_values(value):
        """Redact every absolute path inside a JSON-ish value.

        Audit 2026-12-15 (loop-memory 0.4.27): the client-discovery
        block reports where each client keeps its config -- all of
        them under the home directory -- so it carried the account
        name and the home layout on a **public** route.  ``redact_path``
        only rewrites a path that is under the home directory or the
        per-user temporary root, and leaves everything else alone.
        """
        if isinstance(value, str):
            if value.startswith(("/", "\\")) or (
                len(value) > 2 and value[1] == ":"
            ):
                return redact_path(value)
            return value
        if isinstance(value, list):
            return [_redact_path_values(v) for v in value]
        if isinstance(value, dict):
            return {k: _redact_path_values(v) for k, v in value.items()}
        return value

    @app.get("/api/healthz")
    def healthz():
        """Liveness probe.

        Audit 2026-09-24. Returns 200 as long as the process is
        responsive. **Does not** touch the SQLite store — so the
        probe cannot deadlock behind a slow writer and cannot give
        a false negative when the DB is briefly busy. Use this for
        ``livenessProbe`` in Kubernetes / launchd keepalive scripts.
        """
        return {"status": "ok", "ts": time.time()}

    @app.get("/api/readyz")
    def readyz():
        """Readiness probe.

        Audit 2026-09-24. Verifies the SQLite store is reachable AND
        responsive (one trivial ``PRAGMA quick_check`` round-trip
        inside a 1-second budget). Returns ``{"status": "ok"}`` on
        success, or ``{"status": "degraded", "error": "..."}`` with
        HTTP 503 when the DB is unhealthy. Use this for
        ``readinessProbe`` so a degraded loop-memory is taken out of
        a load-balancer rotation until it recovers.
        """
        import sqlite3 as _sq3
        try:
            with _sq3.connect(str(store.path), timeout=1.0) as c:
                c.execute("PRAGMA quick_check").fetchone()
            return {"status": "ok", "ts": time.time()}
        except Exception as e:
            return JSONResponse(
                {"status": "degraded", "error": str(e)},
                status_code=503,
            )

    @app.get("/")
    def index():
        """Serve the dashboard HTML with the i18n JSONs inlined.

        The dashboard renders its UI from string keys like
        ``tab.wiki`` looked up via ``t()`` in ``store.js``. Until the
        i18n JSON files finish loading, ``t()`` would return the raw
        key (e.g. ``tab.wiki``) — which the user perceived as
        English-looking code-style text on every hard refresh
        ("页面先变英文再转中文").

        The fix is to inline both dictionaries as ``<script
        type="application/json">`` tags in the HTML so ``store.js``
        can read them synchronously at module init time, before Vue
        even mounts. The total inline payload is ~60KB (the two
        JSON files), which is acceptable for a single full-page
        load — and crucially, it eliminates the hydration race.

        Reads the JSONs from disk on every request so an i18n edit
        is picked up on the next hard refresh without a server
        restart. Cheap (<1ms on local SSD).
        """
        index_path = static_dir / "index.html"
        if not index_path.exists():
            return JSONResponse({"error": "index.html missing"}, status_code=500)
        try:
            html = index_path.read_text(encoding="utf-8")
        except Exception:
            return FileResponse(str(index_path))
        try:
            en_json = (static_dir / "i18n" / "en.json").read_text(encoding="utf-8")
            zh_json = (static_dir / "i18n" / "zh.json").read_text(encoding="utf-8")
            # Inject the JSON verbatim into <script type="application/json">.
            # The browser treats that script type as raw CDATA — every
            # byte inside (including `"`, `<`, `>`, `&`) passes through
            # to ``JSON.parse`` unchanged. HTML-escaping the JSON
            # instead would turn `"` into ``&quot;`` and silently break
            # ``JSON.parse`` (which the user notices as "all types"
            # first rendering English then snapping to Chinese on hard
            # refresh). The only real risk is the closing </script>
            # sequence appearing inside a JSON string, which we
            # neutralise with a reverse-solidus escape — a comment-out
            # JSON-safe way of breaking up the tag.
            en_safe = en_json.replace("</script>", "<\\/script>")
            zh_safe = zh_json.replace("</script>", "<\\/script>")
            # Inject the two payloads right before main.js so they
            # exist when store.js evaluates.
            inject = (
                '<script type="application/json" id="loop-i18n-en">'
                + en_safe + "</script>"
                '<script type="application/json" id="loop-i18n-zh">'
                + zh_safe + "</script>"
            )
            marker = '<script type="module" src="static/js/main.js"></script>'
            if marker in html:
                html = html.replace(marker, inject + marker, 1)
            else:
                # Fallback: inject before </body>
                html = html.replace("</body>", inject + "</body>", 1)
        except Exception:
            # If the i18n files are missing or unreadable, fall back
            # to the bare HTML — ``store.js`` will then load them
            # over HTTP (with the old flash behaviour, but at least
            # the page still renders).
            pass
        from fastapi.responses import HTMLResponse  # type: ignore
        return HTMLResponse(html)


    @app.get("/api/llm-audit")
    def llm_audit(limit: int = 50, kind: str | None = None, since: float | None = None):
        from ...storage.sqlite_store import LLMAuditStore
        audit = LLMAuditStore(store)
        recent = audit.recent(limit=limit, kind=kind)
        s = audit.stats(since_ts=since)
        return {"recent": recent, "stats": s}

    # ====================================================================
    # /api/write-guard — live drop counts + last-rejected timestamps
    # ====================================================================


    @app.get("/api/write-guard")
    def write_guard(window_hours: float = 24 * 7):
        from ...storage.sqlite_store import WriteGuardDropStore
        ds = WriteGuardDropStore(store)
        return ds.summary(window_hours=window_hours)


    @app.get("/api/source-health")
    def source_health():
        """Detect per-source ingest staleness + launchd hook status.

        Statuses:
          - fresh:    last ingest within 24h
          - stale:    24h - 7d
          - silent:   > 7d
          - never:    no memories yet
        """
        import subprocess as _sp
        now = time.time()
        with store._conn() as c:
            # Normalize per-thread codex sources to a single bucket so the
            # health view shows one row per real source.
            rows = c.execute(
                """SELECT COALESCE(source, 'unknown') AS s,
                          COUNT(*) AS c,
                          MAX(created_at) AS last_ts
                   FROM memories GROUP BY s"""
            ).fetchall()
            bucket = {}
            for r in rows:
                key = r['s'].split('/')[0] if '/' in r['s'] else r['s']
                if key not in bucket or r['last_ts'] > bucket[key]['last_ts']:
                    bucket[key] = {'c': r['c'], 'last_ts': r['last_ts']}
            rows = [
                {'s': k, 'c': v['c'], 'last_ts': v['last_ts']}
                for k, v in bucket.items()
            ]
            rows.sort(key=lambda x: -x['c'])
        sources = []
        healthy_count = 0
        for r in rows:
            last_ts = r["last_ts"] or 0
            age_h = (now - last_ts) / 3600 if last_ts else None
            if age_h is None:
                status = "never"
                hint = "no memories yet -- check the watcher is running"
            elif age_h <= 24:
                status = "fresh"; healthy_count += 1
                hint = "OK ingesting normally"
            elif age_h <= 24 * 7:
                status = "stale"
                hint = "WARN no ingest in " + str(int(age_h // 24)) + "d -- check the hook"
            else:
                status = "silent"
                hint = "DEAD silent for " + str(int(age_h // 24)) + "d -- hook likely dead"
            sources.append({
                "source": r["s"],
                "count": r["c"],
                "last_ts": last_ts,
                "age_hours": round(age_h, 1) if age_h is not None else None,
                "status": status,
                "hint": hint,
            })
        # Detected launchd hooks
        hooks = []
        try:
            out = _sp.run(
                ["launchctl", "list"],
                capture_output=True, text=True, timeout=3,
            )
            for line in out.stdout.splitlines():
                if "loopmemory" in line.lower():
                    hooks.append(line.strip())
        except Exception:
            pass
        # Overall
        statuses = [s["status"] for s in sources]
        if statuses and all(s in ("never", "silent") for s in statuses):
            overall = "silent"
        elif any(s in ("silent", "stale") for s in statuses):
            overall = "degraded"
        else:
            overall = "healthy"
        return {
            "sources": sources,
            "hooks": hooks,
            "overall": overall,
            "healthy_count": healthy_count,
            "checked_at": now,
        }

    # ------------------------------------------------------------------
    # Client integration: ``install-hooks`` endpoint.
    #
    # Until 2026-07 the only way to wire Codex/Claude/Hermes up to the
    # loop-memory MCP + SessionStart inject was the CLI command
    # ``loop-memory install-hooks`` — invisible from the web UI. Users
    # had to find the README, the doctor command, or the wiki page.
    # This endpoint + Diagnostic modal give the user a single button
    # that configures every detected CLI in one shot.
    # ------------------------------------------------------------------


    @app.get("/api/install-hooks")
    def install_hooks_status():
        """Inspect detected clients + their MCP/hook state (read-only).

        Returns a per-client status map + a hint of what would happen
        if the user pressed the 'configure all' button.
        """
        from pathlib import Path as _P
        try:
            from ...cli.commands.diag import _detect_clients as _dc
            clients = _dc()
        except Exception as e:
            return {"ok": False, "error": str(e), "clients": {}}
        return {
            "ok": True,
            # Audit 2026-12-15 (loop-memory 0.4.27): this route is
            # public, so the client config paths (all of them under
            # the home directory) are redacted here too.
            "clients": _redact_path_values(clients),
            "configured_count": sum(1 for c in clients.values() if c.get("mcp_configured")),
            "installed_count":  sum(1 for c in clients.values() if c.get("installed")),
        }


    @app.post("/api/install-hooks")
    def install_hooks_run():
        """Run ``loop-memory install-hooks`` programmatically.

        Re-uses the same code path the CLI does so a UI click produces
        an identical result to ``loop-memory install-hooks`` typed at
        the shell. Returns the per-client actions so the UI can show
        confirmation rows.
        """
        try:
            from ...cli.commands.hooks import (
                _install_codex, _install_claude, _install_hermes, _openclaw_hint,
            )
            from pathlib import Path as _P
            home = _P.home()
            actions = []
            _install_codex(home, actions)
            _install_claude(home, actions)
            _install_hermes(home, actions)
            _openclaw_hint(home, actions)
            try:
                from ...cli.commands.diag import _detect_clients as _dc
                clients_after = _dc()
            except Exception:
                clients_after = {}
            return {
                "ok": True,
                "actions": actions,
                "clients": clients_after,
                "note": "Restart your CLI to pick up the new MCP server + hooks.",
            }
        except Exception as e:
            return {"ok": False, "error": str(e), "actions": []}


    @app.get("/api/diag")
    def diag():
        """JSON version of ``loop-memory doctor``.

        Used by the web UI "Run doctor" modal so the user sees
        what's installed / wired / broken without opening a shell.
        """
        from pathlib import Path as _Path
        import json as _json
        import shutil as _shutil
        import urllib.request as _ur
        from ...cli.commands.diag import (
            _detect_clients, _detect_watcher,
        )
        from ...llm.providers import default_config
        from ...security import (
            account_for, backend_display_name, has_secret,
        )
        cli_path = _shutil.which("loop-memory")
        server_running = False
        try:
            with _ur.urlopen("http://127.0.0.1:7767/api/stats", timeout=1) as r:
                server_running = r.status == 200
        except Exception:
            server_running = False
        # Provider + key status
        try:
            cfg = store.get_setting("llm_consolidator", default_config())
            provider = cfg.get("provider") or "echo"
            if provider != "echo":
                account = cfg.get("api_key_account") or account_for(provider)
                api_key_set = bool(has_secret(account))
            else:
                api_key_set = None
        except Exception:
            cfg = {}
            provider = "echo"
            api_key_set = None
        try:
            n_mem = store.count_memories()
            n_sess = store.count_sessions()
            n_wiki = store.count_wiki_pages()
            n_ent = store.count_entities()
        except Exception:
            n_mem = n_sess = n_wiki = n_ent = 0
        clients = _redact_path_values(_detect_clients())
        return {
            "cli_on_path": cli_path is not None,
            # Audit 2026-12-15 (loop-memory 0.4.27): an absolute path
            # carries the account name and the home-directory layout,
            # and ``/api/diag`` is a **public** route -- no bearer token
            # needed.  The home directory becomes ``~``; the CLI path
            # is redacted the same way.
            "cli_path": redact_path(cli_path) if cli_path else None,
            "db_path": redact_path(str(_Path(DEFAULT_DB))),
            "db_exists": _Path(DEFAULT_DB).exists(),
            "server_running": server_running,
            "clients": clients,
            "watcher_running": _detect_watcher(),
            "provider": provider,
            "model": cfg.get("model") if cfg else None,
            "secret_backend": backend_display_name(),
            "api_key_set": api_key_set,
            "counts": {
                "memories": n_mem, "sessions": n_sess,
                "wiki": n_wiki, "entities": n_ent,
            },
        }


    @app.get("/api/stats")
    def stats():
        return store.stats()


    @app.get("/api/recall")
    def recall(query: str, limit: int = 10, include: str = "memories,wiki,entities",
              bump: int = 1, source: str | None = None,
              mode: str = "hybrid", level: int = 1,
              as_of: str | None = None,
              # Audit 2026-10-18: bi-temporal *validity-window* filter
              # -- distinct from ``as_of`` (which routes through the
              # supersession-chain ``recall_as_of()``). When set, the
              # standard ``recall()`` / ``recall_hybrid()`` path drops
              # memories whose ``valid_at > validity_at`` or
              # ``invalid_at <= validity_at``. Complements ``as_of`` for
              # callers that want "show me what's currently in its
              # validity window" without walking the supersession chain.
              validity_at: str | None = None,
              max_chars: int | None = None,
              # Audit 2026-10-25 (loop-memory 0.4.16): latest-only
              # mode. ``latest_only=1`` collapses the answer to one
              # row per logical fact (Mem0 v2 parity) -- rows outside
              # their validity window are dropped, subject-key slots
              # collapse to their newest live row, and near-duplicate
              # texts collapse to the newest one.
              latest_only: int = 0,
              # Audit 2026-11-15 (loop-memory 0.4.22): optional
              # agent / user namespace. The predicate is applied in
              # the store's SQL, so the ``limit`` counts only the
              # caller's own rows. Unset (the default) keeps the
              # dashboard's "see everything" behaviour.
              agent_id: str | None = None,
              user_id: str | None = None):
        """Unified recall — wiki + memories + entities in one ranked stream.

        ``mode`` is 'hybrid' (default) for BM25+semantic+entity RRF,
        or 'legacy' for the old LIKE-based recall. Hybrid is what the
        dashboard Timeline + MCP + CLI use; legacy is kept for
        benchmarking and for skipping the FTS5 rebuild on huge DBs.

        ``source`` enables per-source knowledge scope: only wiki pages
        whose scope is 'global' OR contains this source are returned,
        and memories whose source matches this token are boosted. The
        dashboard passes the currently-active client (codex/claude/
        hermes/openclaw); the MCP/CLI tools pass the calling client.

        ``as_of`` (audit 2026-09-20, loomcycle v1.33+) enables
        bi-temporal recall: a float epoch OR an ISO-8601 string that
        answers "what did we know about this query at that moment?".
        When unset (default) the call returns the latest answer
        (preserves the pre-0.4.9 contract). When set, the call
        routes through ``MemoryStore.recall_as_of``.

        ``level`` (audit 2026-10-05) is the OpenViking-style
        tiered-loader knob: 0 = L0 abstract ladder rung (titles +
        tags + abstract only, never the full ``text`` / ``body``),
        1 = L1 default (full ``text``, ``body`` capped at 800),
        2 = L2 (full body, full text).

        ``max_chars`` (audit 2026-10-05) caps the total payload
        (sum of ``text`` + ``body`` across all hits) so an agent
        loop can ask for a bounded retrieval. ``None`` (default)
        preserves the byte-identical legacy payload. Source:
        vectorize-io/hindsight v0.10.2 "concise extraction by
        default" + aiming-lab/SimpleMem ICML'26 semantic-lossless-
        compression.

        ``agent_id`` / ``user_id`` (audit 2026-11-15, loop-memory
        0.4.22) restrict the answer to one agent / user namespace.
        Rows with a NULL ``agent_id`` / ``user_id`` are global and
        stay visible to everyone.
        """
        # Audit 2026-11-15 (loop-memory 0.4.22): a blank namespace
        # means "not specified" -- never "match nothing".
        agent_id = (agent_id or "").strip() or None
        user_id = (user_id or "").strip() or None
        wanted = tuple(s.strip() for s in include.split(",") if s.strip())
        if not wanted:
            wanted = ("memories", "wiki", "entities")
        # Audit 2026-12-15 (loop-memory 0.4.27): a bounded limit like
        # every other read route, and the limit that was actually
        # applied reported back, so a caller can tell a short answer
        # from a truncated one.
        limit = min(max(limit, 1), 500)
        # Coerce max_chars to ``int | None`` so the route accepts
        # ``?max_chars=`` (empty) and ``?max_chars=0`` as "no cap".
        if max_chars is not None:
            try:
                max_chars = int(max_chars)
            except (TypeError, ValueError):
                max_chars = None
            if max_chars is not None and max_chars <= 0:
                max_chars = None
        if as_of is not None and str(as_of).strip():
            try:
                r = store.recall_as_of(
                    query,
                    as_of,
                    limit=limit,
                    include=wanted,
                    bump_signals=bool(bump),
                    source=source,
                    max_chars=max_chars,
                    level=level,
                    agent_id=agent_id,
                    user_id=user_id,
                )
                recall_mode = "as_of"
            except ValueError as e:
                raise HTTPException(400, str(e))
        elif mode == "legacy" or not hasattr(store, "recall_hybrid"):
            try:
                r = store.recall(
                    query,
                    limit=limit,
                    include=wanted,
                    bump_signals=bool(bump),
                    source=source,
                    max_chars=max_chars,
                    level=level,
                    # Audit 2026-10-18: only pass when caller
                    # supplied something so the default-None legacy
                    # contract holds.
                    as_of_ts=(validity_at if (validity_at and str(validity_at).strip()) else None),
                    # Audit 2026-10-25: one answer per fact.
                    latest_only=bool(latest_only),
                    # Audit 2026-11-15: namespace predicate in SQL.
                    agent_id=agent_id,
                    user_id=user_id,
                )
            except ValueError as e:
                # Invalid ``validity_at`` -> 400 (audit 2026-10-18)
                # so the HTTP surface mirrors ``as_of``'s contract.
                raise HTTPException(400, str(e))
            recall_mode = mode
        else:
            try:
                r = store.recall_hybrid(
                    query, limit=limit, include=wanted,
                    bump_signals=bool(bump), source=source, level=level,
                    max_chars=max_chars,
                    as_of_ts=(validity_at if (validity_at and str(validity_at).strip()) else None),
                    # Audit 2026-10-25: one answer per fact.
                    latest_only=bool(latest_only),
                    # Audit 2026-11-15: namespace predicate in SQL.
                    agent_id=agent_id,
                    user_id=user_id,
                )
            except ValueError as e:
                raise HTTPException(400, str(e))
            recall_mode = mode
        return {
            "validity_at": validity_at,
            "query": query,
            "tokens": r.get("tokens", []),
            "memories": r.get("memories", []),
            "wiki": r.get("wiki", []),
            "entities": r.get("entities", []),
            "mode": recall_mode,
            "source": source,
            "level": level,
            "as_of": as_of,
            "max_chars": max_chars,
            "latest_only": bool(latest_only),
            "applied_limit": limit,
        }


    @app.post("/api/export/okf")
    def export_okf(body: dict):
        """Audit 2026-09-20: OKF v0.2 bundle export.

        Body shape::

            {
              "out_dir": "/abs/path/to/out",
              "scope":   "global"   # optional: "global" or a source token
            }

        Writes one ``.md`` file per wiki page under
        ``<out_dir>/pages/<slug>.md`` plus an ``index.md`` index.
        See ``MemoryStore.export_okf`` for the field-mapping
        contract. Audit 2026-09-23: ``out_dir`` is rejected if it
        points at the live store or a system / sensitive directory.
        """
        from ._shared import _safe_resolve_path as _safe_path
        out_dir = (body.get("out_dir") or "").strip()
        if not out_dir:
            raise HTTPException(400, "out_dir is required")
        scope = body.get("scope")
        if scope is not None:
            scope = str(scope).strip() or None
        try:
            safe_dir = _safe_path(out_dir, kind="write", live_db_path=str(store.path))
        except ValueError as e:
            raise HTTPException(400, str(e))
        try:
            r = store.export_okf(safe_dir, scope_filter=scope)
        except Exception as e:
            raise HTTPException(500, f"export-okf failed: {e}")
        return r

    @app.post("/api/import/okf")
    def import_okf(body: dict):
        """Audit 2026-09-27: OKF v0.2 bundle import.

        Body shape::

            {
              "in_dir":         "/abs/path/to/bundle",
              "scope":          "global",          # optional
              "dry_run":        false,             # optional
              "skip_conflicts": false              # optional
            }

        Walks ``<in_dir>/index.md`` + ``<in_dir>/pages/*.md`` and
        upserts each page as a wiki row keyed on ``(scope, slug)``.
        ``in_dir`` is validated by ``_safe_resolve_path`` (live DB
        + system dirs are still refused; per-user temp is OK).
        Returns the same summary dict as the CLI handler.
        """
        from ._shared import _safe_resolve_path as _safe_path
        in_dir = (body.get("in_dir") or "").strip()
        if not in_dir:
            raise HTTPException(400, "in_dir is required")
        scope = body.get("scope")
        if scope is not None:
            scope = str(scope).strip() or None
        dry_run = bool(body.get("dry_run", False))
        skip_conflicts = bool(body.get("skip_conflicts", False))
        try:
            safe_dir = _safe_path(in_dir, kind="read", live_db_path=str(store.path))
        except ValueError as e:
            raise HTTPException(400, str(e))
        try:
            r = store.import_okf(
                safe_dir,
                scope=scope,
                dry_run=dry_run,
                skip_conflicts=skip_conflicts,
            )
        except Exception as e:
            raise HTTPException(500, f"import-okf failed: {e}")
        return r

    @app.get("/api/recall/outline")
    def recall_outline(query: str = "", limit: int = 12,
                       include: str = "memories,wiki,entities",
                       bump: int = 0, source: str | None = None,
                       max_chars: int | None = None):
        """Audit 2026-09-13 — L0 outline recall (tigerless-labs/agent-memory
        v0.3.0 recall ladder pattern).

        Returns the same ranked lists as ``GET /api/recall`` but each
        hit carries only ``id`` + ``kind`` + ``abstract`` (≤80 chars)
        + ``score`` + ``why`` -- never the full ``text`` / ``body``.
        Use this when an agent needs to *decide* which candidate to
        open; once it has picked an id, fetch the body via
        ``GET /api/memories/{id}`` or ``GET /api/wiki/{slug}``.

        ``bump`` defaults to 0 so the L0 listing does not inflate
        ``recall_count`` before the agent has actually decided to read
        the body. Set ``bump=1`` only when the agent commits to the
        candidate set.

        ``max_chars`` (audit 2026-10-05) caps the total payload of
        the *abstracts* across all returned hits so a downstream UI
        never has to hand-trim a giant chip stream. ``None``
        (default) keeps the legacy byte-identical abstract ladder
        rung.
        """
        if not query:
            raise HTTPException(status_code=400, detail="query is required")
        wanted = tuple(s.strip() for s in include.split(",") if s.strip())
        if not wanted:
            wanted = ("memories", "wiki", "entities")
        if max_chars is not None:
            try:
                max_chars = int(max_chars)
            except (TypeError, ValueError):
                max_chars = None
            if max_chars is not None and max_chars <= 0:
                max_chars = None
        r = store.recall_paths(
            query,
            limit=limit,
            include=wanted,
            bump_signals=bool(bump),
            source=source,
            max_chars=max_chars,
        )
        return {
            "query": query,
            "tokens": r.get("tokens", []),
            "memories": r.get("memories", []),
            "wiki": r.get("wiki", []),
            "entities": r.get("entities", []),
            "mode": "outline",
            "source": source,
            "max_chars": max_chars,
        }


    @app.get("/api/agents")
    def list_agents_route():
        """Audit 2026-09-13 — list all registered agents (Mem0 CLI
        ``init --agent`` pattern). Each entry includes ``name``,
        ``scope``, ``created_at``, ``last_seen_at``,
        ``hooks_installed`` so a user can answer "which CLIs are
        wired into this store?" with a single HTTP GET.
        """
        return {"agents": store.list_agents()}


    @app.post("/api/init/agent")
    def init_agent_route(body: dict):
        """Audit 2026-09-13 — register (or refresh) a named agent.

        Body keys (all optional except ``name``):
          - ``name`` (str, required) — e.g. ``"codex"``, ``"claude"``,
            ``"hermes"``, ``"openclaw"``, or a custom name.
          - ``scope`` (str, default ``"global"``) — reserved for
            future per-source isolation; today always ``"global"``.
          - ``install_hooks`` (bool, default ``false``) — when true,
            also runs the equivalent of ``install-hooks`` so MCP +
            SessionStart files are written for codex/claude/hermes if
            those clients are installed locally. Best-effort: a hook
            failure does not fail the registration.

        Idempotent — re-registering an existing name just bumps
        ``last_seen_at``. Returns the persisted row.
        """
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        name = (body.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        scope = (body.get("scope") or "global").strip() or "global"
        want_hooks = bool(body.get("install_hooks", False))
        rec = store.register_agent(name, scope=scope, hooks_installed=want_hooks)
        if want_hooks:
            # Best-effort: write MCP + SessionStart hooks for whatever
            # local CLI clients the user has installed. We don't
            # surface the per-client summary here; ``install-hooks``
            # already prints its own summary when run from the CLI.
            try:
                from ...cli.commands.hooks import run_install_hooks
                run_install_hooks([])
            except Exception:
                pass
        return rec


    @app.get("/api/pipeline")
    def pipeline_dashboard_route():
        """5-stage data flow dashboard. See handlers.pipeline_dashboard."""
        return pipeline_dashboard(store)


    @app.get("/api/pipeline/{stage}/items")
    def pipeline_stage_items_route(stage: str, limit: int = 50):
        """Drill-down: see handlers.pipeline_stage_items."""
        return pipeline_stage_items(store, stage, limit=limit)


    @app.get("/api/pipeline/score-distribution")
    def score_distribution(limit: int = 1000):
        """Bucket every memory's score into 10 bins (0.0–0.1, 0.1–0.2, ...)
        for the dashboard's score-distribution chart."""
        bins = [0] * 10
        now = time.time()
        rows = store.list_memories(limit=limit)
        for m in rows:
            sig = store.get_signal(m.id)
            comps = MemoryStore.score_components(
                importance=m.importance or 0.0,
                created_at=m.created_at,
                now=now,
                recall_count=sig["recall_count"],
                last_recalled_at=sig["last_recalled_at"],
                positive=sig["positive"],
                negative=sig["negative"],
                half_life_days=30.0,
            )
            idx = min(9, int(comps["score"] * 10))
            bins[idx] += 1
        return {
            "bins": [{"range": [i/10, (i+1)/10], "count": bins[i]} for i in range(10)],
            "total": sum(bins),
            "sampled": len(rows),
        }


    @app.get("/api/pipeline/decay-stats")
    def decay_stats():
        """How is the average score decaying over time? Bins memories by
        age bucket so the dashboard can show 'fresh memories still rank
        high, 60-day-old memories have decayed to X%'."""
        now = time.time()
        buckets = [
            ("<1d",  0,    86400),
            ("1-7d",  86400,    7*86400),
            ("7-30d", 7*86400,  30*86400),
            ("30-90d", 30*86400, 90*86400),
            (">90d",  90*86400, 10**9),
        ]
        out = []
        for label, lo, hi in buckets:
            mems = store.list_memories(since=now-hi, until=now-lo, limit=2000)
            if not mems:
                out.append({"label": label, "count": 0, "avg_score": 0,
                            "avg_recency": 0, "avg_usage": 0})
                continue
            rec_sum = use_sum = sc_sum = 0.0
            for m in mems:
                sig = store.get_signal(m.id)
                c = MemoryStore.score_components(
                    importance=m.importance or 0.0, created_at=m.created_at,
                    now=now, recall_count=sig["recall_count"],
                    last_recalled_at=sig["last_recalled_at"],
                    positive=sig["positive"], negative=sig["negative"],
                    half_life_days=30.0,
                )
                sc_sum += c["score"]; rec_sum += c["recency"]; use_sum += c["usage"]
            n = len(mems)
            out.append({"label": label, "count": n,
                        "avg_score": round(sc_sum/n, 3),
                        "avg_recency": round(rec_sum/n, 3),
                        "avg_usage": round(use_sum/n, 3)})
        return {"buckets": out}


    @app.get("/api/signals")
    def signals(kind: str = "recall_count", limit: int = 10):
        """Top-N memories by a usage signal column (recall / 👍 / 👎)."""
        rows = store.top_signals(kind=kind, limit=limit)
        return {
            "kind": kind,
            "items": [
                {
                    "id": r["id"],
                    "kind": r.get("kind"),
                    "text": r.get("text") or "",
                    "importance": r.get("importance") or 0.0,
                    "score": r.get("score") or 0.0,
                    "recall_count": r.get("recall_count") or 0,
                    "positive": r.get("positive") or 0,
                    "negative": r.get("negative") or 0,
                }
                for r in rows
            ],
        }
