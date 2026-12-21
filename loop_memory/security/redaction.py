"""Redaction for the surfaces that answer without a token.

Audit 2026-12-15 (loop-memory 0.4.27).

Two things were leaking from the read-only, **public** routes (the ones
that need no bearer token):

* the **absolute path** of the store -- ``/Users/<name>/.loop_memory/
  loop_memory.db`` -- which carries the account name and the layout of
  the home directory;
* the **query string** of a request -- ``/api/recall?q=...`` -- which
  carries the user's own words: what they searched for, what they
  remembered, what they asked about.

Both were fixed upstream in the same window: claude-mem v17.11.0 (#7269)
stopped ``GET /api/stats`` from returning the database file path, and
hindsight v1.3.3 (#7497) stopped logging the user's query at INFO.

The helpers here do the two jobs, and they are shared so that a third
surface cannot forget one of them.
"""
from __future__ import annotations

import os
import tempfile

__all__ = ["redact_home", "redact_query", "redact_path"]


def redact_home(path: str | os.PathLike | None) -> str:
    """Replace the user's home directory with ``~``.

    ``/Users/smartfind/.loop_memory/loop_memory.db`` becomes
    ``~/.loop_memory/loop_memory.db``: the path still says *where* the
    store lives, and no longer says *who* runs it. A path outside the
    home directory is returned unchanged -- it carries no account name.
    """
    if not path:
        return ""
    text = str(path)
    home = os.path.expanduser("~")
    if not home or home == os.sep:
        return text
    home = home.rstrip(os.sep)
    if text == home:
        return "~"
    if text.startswith(home + os.sep):
        return "~" + text[len(home):]
    return text


def redact_path(path: str | os.PathLike | None) -> str:
    """Redact a path for a public surface: the home directory *and*
    the per-user temporary root.

    macOS puts the temporary directory under
    ``/var/folders/<xx>/<uid-hash>/T/`` -- the ``<uid-hash>`` is
    derived from the account, so it identifies the user just as the
    home directory does.  A path under it becomes ``<tmp>/...``.
    """
    text = redact_home(path)
    try:
        tmp = tempfile.gettempdir()
    except Exception:  # pragma: no cover - defensive
        return text
    if not tmp or tmp == os.sep:
        return text
    tmp = tmp.rstrip(os.sep)
    if text == tmp:
        return "<tmp>"
    if text.startswith(tmp + os.sep):
        return "<tmp>" + text[len(tmp):]
    return text


def redact_query(full_path: str | None) -> str:
    """Keep the query parameter **names**, drop their values.

    ``/api/recall?q=my private password&limit=8`` becomes
    ``/api/recall?q=<redacted>&limit=<redacted>``: the access log
    still shows which endpoint was called and which parameters it
    carried, and no longer stores the user's own words on disk.

    The path itself is left alone -- it is a route, not content.
    """
    if not full_path:
        return ""
    path, sep, query = str(full_path).partition("?")
    if not sep or not query:
        return str(full_path)
    parts: list[str] = []
    for chunk in query.split("&"):
        if not chunk:
            continue
        name, eq, _value = chunk.partition("=")
        parts.append(f"{name}=<redacted>" if eq else name)
    return path + "?" + "&".join(parts)
