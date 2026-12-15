"""Text helpers."""

from __future__ import annotations

import re

_NON_ALNUM = re.compile(r"[^A-Za-z0-9]+")


def slugify(title: str) -> str:
    """Lowercase ``title`` and join its ASCII letter and digit runs with hyphens."""
    return _NON_ALNUM.sub("-", title).strip("-").lower()
