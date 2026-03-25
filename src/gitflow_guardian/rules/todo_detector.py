from __future__ import annotations

import re
from typing import Final

_TODO_DEBUG_PATTERNS: Final[list[tuple[str, str]]] = [
    ("TODO", r"\bTODO\b"),
    ("FIXME", r"\bFIXME\b"),
    ("DEBUG", r"\bDEBUG\b"),
    ("debugger", r"\bdebugger\b"),
    ("print(", r"\bprint\s*\("),
    ("console.log", r"\bconsole\.log\b"),
    ("console.debug", r"\bconsole\.debug\b"),
]


def detect_todo_debug(diff_text: str) -> list[str]:
    """
    Best-effort detector for TODO/FIXME/debug remnants inside a diff/patch.

    Returns a list of labels (dedupe is responsibility of the caller).
    """
    hits: list[str] = []
    for label, pattern in _TODO_DEBUG_PATTERNS:
        if re.search(pattern, diff_text, flags=re.IGNORECASE):
            hits.append(label)
    return hits

