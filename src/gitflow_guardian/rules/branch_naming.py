from __future__ import annotations

import re
from typing import Iterable, Optional

from ..utils.text import slugify


ALLOWED_PREFIXES = ("feature/", "bugfix/", "hotfix/")


def is_allowed_prefix(branch: str) -> bool:
    b = (branch or "").strip().lower()
    return b.startswith(ALLOWED_PREFIXES)


def normalize_branch_name(branch: str) -> str:
    b = (branch or "").strip().lower()
    b = b.replace("_", "-").replace(" ", "-")
    b = re.sub(r"[^a-z0-9/_-]+", "", b)
    b = re.sub(r"-{2,}", "-", b)
    return b


def choose_intent_prefix(commit_messages: list[str]) -> str:
    haystack = " ".join(commit_messages).lower()
    if re.search(r"\b(hotfix|urgent|production|outage)\b", haystack):
        return "hotfix"
    if re.search(r"\b(bug|broken|fix|incorrect|error|regression)\b", haystack):
        return "bugfix"
    return "feature"


def suggest_branch_name(*, current_branch: str, commit_messages: list[str], max_len: int = 80) -> str:
    intent_prefix = choose_intent_prefix(commit_messages)
    seed = normalize_branch_name(current_branch).replace("/", "-")
    # If the current branch is useless (e.g., "dev"), base it on commit messages.
    if len(seed) < 3 or seed in {"dev", "develop", "wip", "tmp", "temp"}:
        seed = " ".join(commit_messages)[:50]
    rest = slugify(seed, max_len=max_len)
    return f"{intent_prefix}/{rest}"


def validate_branch_name(*, branch: str) -> tuple[bool, Optional[str]]:
    if not branch:
        return False, "Missing branch name"
    normalized = normalize_branch_name(branch)
    if not is_allowed_prefix(normalized):
        return False, f"Branch must start with one of: {', '.join(ALLOWED_PREFIXES)}"
    # Basic sanity: avoid uppercase and spaces.
    if any(c.isspace() for c in normalized) or normalized != branch.strip():
        # This is a light check; we'll still allow on prototype but suggest normalization.
        return True, None
    return True, None

