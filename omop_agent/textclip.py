"""Cutting text that may quote a record value (dependency-free, so any module may import it)."""

from __future__ import annotations


def clip(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters, a cut marked with "…". Every error that is cut
    is cut with this: a cut can drop the quote that closes a record value, and a marked cut never
    ends the way PostgreSQL's hints do, so ``redact_error`` withholds what follows a value's own
    "HINT:" instead of taking it for the server's hint."""
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"
