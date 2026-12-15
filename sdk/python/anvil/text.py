"""Text helpers."""

from __future__ import annotations

import re

_NON_ALNUM = re.compile(r"[^A-Za-z0-9]+")


def slugify(title: str) -> str:
    """Lowercase ``title`` and join its ASCII letter and digit runs with hyphens."""
    return _NON_ALNUM.sub("-", title).strip("-").lower()


def page_window(total: int, page: int, size: int) -> tuple[int, int]:
    """Return the half-open ``(start, end)`` item range for 1-based ``page``.

    The last page may be partial; a page past the end gives ``(total, total)``.
    Raises ``ValueError`` if ``total`` is negative or ``page`` or ``size`` is below 1.
    """
    if total < 0:
        raise ValueError(f"total must be >= 0, got {total}")
    if page < 1:
        raise ValueError(f"page must be >= 1, got {page}")
    if size < 1:
        raise ValueError(f"size must be >= 1, got {size}")
    start = min((page - 1) * size, total)
    return start, min(start + size, total)
