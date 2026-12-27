"""Epoch timestamps: one unit, whatever the caller passes.

Audit 2026-12-21 (loop-memory 0.4.28).

Loop Memory stores every timestamp as **epoch seconds**. The
timestamps a *caller* sets -- ``remember(created_at=...)``,
``POST /api/v1/memories``, a session's ``started_at`` -- are taken at
face value, and a caller that passes **milliseconds** (the JavaScript
``Date.now()`` reflex) was silently stored a thousand times too far
in the future.

Nothing warned about it, because a millisecond timestamp is a
perfectly valid float. The row simply:

* sorted to the **front** of every ordering (the cursor walk, the
  list, the "newest" queries);
* **won** the ``latest_only`` fold even when it was older in reality,
  so the answer to "what is the retry budget?" was the opposite
  value; and
* lived a thousand times longer than its TTL asked for.

Upstream pattern reference (no code copied):
``thedotmack/claude-mem`` v17.20.0 (2026-12-21) -- "Records saved in
seconds and records saved in milliseconds are compared as the same
moment for prompts, hook matches, tool activity, observer gaps, the
sync recovery preview, prompt retries and capture receipts"
(#7728, #7731, #7765, #7766, #7783, #7791).

The rule here is the same idea from the other side: normalise the
unit **once**, at the write boundary, so every later comparison sees
seconds.
"""
from __future__ import annotations

import math

__all__ = ["normalise_epoch", "looks_like_milliseconds"]

# Epoch **seconds** for any date a person would write down stay below
# this until the year 5138.  Epoch **milliseconds** for any date after
# 1973 are above it.  So the threshold separates the two cleanly.
_MILLISECOND_THRESHOLD = 1e11


def looks_like_milliseconds(value: float) -> bool:
    """Is *value* plainly too large to be epoch seconds?"""
    try:
        return math.isfinite(value) and abs(float(value)) >= _MILLISECOND_THRESHOLD
    except (TypeError, ValueError):
        return False


def normalise_epoch(value: float | int | None) -> float | None:
    """Return *value* in epoch **seconds**.

    ``None`` passes through.  A value that cannot be epoch seconds
    (milliseconds, microseconds, nanoseconds) is divided down until it
    can be -- at most three steps, so a nanosecond timestamp ends up
    in seconds and a seconds timestamp is left exactly as it was.
    """
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return number
    for _ in range(3):          # seconds -> ms -> us -> ns
        if abs(number) < _MILLISECOND_THRESHOLD:
            break
        number /= 1000.0
    return number
