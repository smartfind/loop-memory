"""Fact identity -- the parts of a memory's text that decide whether two
rows state *the same* claim.

Audit 2026-12-07 (loop-memory 0.4.25).

Why this module exists
----------------------
The near-duplicate stage that folds "one answer per fact" used to
compare rows with the *recall* tokenizer, which is tuned for matching
a short query against a long document:

* it drops every token shorter than two characters, so ``0`` and ``5``
  disappear;
* it has no notion of punctuation, so ``>`` / ``<`` / ``=`` disappear.

Both are harmless for retrieval and fatal for identity.  Two rows that
say::

    "retries > 0 means the request failed"
    "retries < 0 means the request failed"

tokenise to the *same* set, so the similarity is 1.0 and the fold
keeps only the newer row.  The agent then asks "when do retries
happen?" and is answered with a fact about a condition that never
holds -- silently, with no error anywhere.

claude-mem hit the same bug and fixed it the same way (v17.2.3,
#6747): *"standalone comparison operators are now part of the title's
identity"*.  This module is that idea, generalised: a row's **claim
signature** is the multiset of comparison operators and numeric
literals it contains, and two rows whose signatures differ never
state the same claim -- no matter how similar their prose looks.

The recall tokenizer itself is left alone on purpose.  It serves
LIKE/BM25 matching, where dropping short tokens and punctuation
helps; changing it would move every lexical-ranking baseline
(audit 2026-11-01, loop-memory 0.4.18).  Identity gets its own
vocabulary instead.
"""
from __future__ import annotations

import re
from typing import Iterable

# Comparison operators, longest match first so ">=" is never read as
# ">" followed by "=".
_OPERATOR_RE = re.compile(r">=|<=|==|!=|<>|=|>|<")

# Numeric literals: integers and decimals **with their sign**.  The
# sign carries the claim ("the budget is -1" and "the budget is 1" are
# different facts), and the recall tokenizer drops it -- it has no
# notion of punctuation.  The sign is only part of the number when it
# is attached to the digits and not preceded by a word character, so
# "version-2" contributes the number 2 and "a - 1" contributes 1.
_NUMBER_RE = re.compile(r"(?<![\w.])[-+]?\d+(?:\.\d+)?")

# A long option ("--verbose") is not the word "verbose".  The recall
# tokenizer drops the dashes, so the two look alike; the signature
# keeps them apart.
_LONG_OPTION_RE = re.compile(r"(?<![\w-])--[A-Za-z][\w-]*")

# Spellings that mean the same operator.
_OPERATOR_ALIASES = {
    "==": "=",
    "<>": "!=",
}


def comparison_operators(text: str) -> tuple[str, ...]:
    """Every comparison operator in *text*, normalised and sorted.

    ``>=``  ``<=``  ``!=``  ``=``  ``<``  ``>``  -- ``==`` folds onto
    ``=`` and ``<>`` folds onto ``!=``.
    """
    if not text:
        return ()
    found = (_OPERATOR_ALIASES.get(raw, raw) for raw in _OPERATOR_RE.findall(text))
    return tuple(sorted(found))


def numeric_literals(text: str) -> tuple[str, ...]:
    """Every numeric literal in *text*, normalised and sorted.

    ``5`` and ``5.0`` are the same number and normalise to the same
    token; ``007`` normalises to ``7``.  The **sign is kept**: ``-1``
    and ``1`` are different numbers and therefore different claims.

    Audit 2026-12-21 (loop-memory 0.4.28): the sign used to be
    dropped, so "the retry budget is -1" and "the retry budget is 1"
    had the *same* claim signature and the near-duplicate fold kept
    only the newer one -- the agent asked about the budget and was told
    the opposite value, with nothing to notice.
    """
    if not text:
        return ()
    out: list[str] = []
    for raw in _NUMBER_RE.findall(text):
        try:
            value = float(raw)
        except ValueError:  # pragma: no cover - the regex guarantees a float
            continue
        if value == int(value):
            value = int(value)
        out.append(str(value))
    return tuple(sorted(out))


def long_options(text: str) -> tuple[str, ...]:
    """Every long option (``--verbose``) in *text*, normalised and sorted.

    A long option is not the word it contains: "--verbose" is a CLI
    flag and "verbose" is an adjective, and the recall tokenizer drops
    the dashes that tell them apart.
    """
    if not text:
        return ()
    return tuple(sorted(set(_LONG_OPTION_RE.findall(text))))


def claim_signature(text: str) -> tuple[str, ...]:
    """The identity key of *text*.

    Two rows may only be folded into one fact when their signatures
    are equal.  A different comparison operator (``>`` vs ``<``), a
    different number (``0`` vs ``5``, ``-1`` vs ``1``) or a long
    option (``--verbose`` vs ``verbose``) means the rows make
    different claims, so they are never near-duplicates of each other.

    Every part of the signature is something the **recall tokenizer
    throws away**: the operators, the sign of a number and the dashes
    of an option.  Those are exactly the characters that decide which
    question a row answers.
    """
    ops = comparison_operators(text)
    nums = numeric_literals(text)
    opts = long_options(text)
    return (
        tuple(f"op:{op}" for op in ops)
        + tuple(f"num:{num}" for num in nums)
        + tuple(f"opt:{opt}" for opt in opts)
    )


def identity_tokens(text: str, base_tokens: Iterable[str] | None = None) -> set[str]:
    """The token set used for near-duplicate clustering.

    The caller's own tokens (the recall tokenizer on the read path,
    the dream job's tokenizer on the write path) plus the comparison
    operators found in *text* -- so a row that says ``>`` is never
    indistinguishable from one that says ``<``.
    """
    tokens = set(base_tokens or ())
    tokens.update(comparison_operators(text))
    return tokens
