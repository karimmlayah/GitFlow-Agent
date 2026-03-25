from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from ..ai.llm_client import LLMClient
from ..ai.prompts import commit_message_review_prompt


@dataclass(frozen=True)
class CommitMessageFinding:
    message: str
    is_meaningful: bool
    issues: list[str]
    heuristic_suggestion: Optional[str]


def heuristic_check_commit_message(message: str) -> CommitMessageFinding:
    """
    Fast heuristic checks. This should never block a push; it only produces guidance.
    """
    msg = (message or "").strip()
    issues: list[str] = []

    if not msg:
        return CommitMessageFinding(message=message, is_meaningful=False, issues=["Empty commit message"], heuristic_suggestion=None)
    if len(msg) < 10:
        issues.append("Too short to be informative")
    if re.search(r"\b(wip|work in progress|update|changes|stuff)\b", msg, flags=re.IGNORECASE):
        issues.append("Looks like a placeholder message")
    if msg.lower().startswith("merge"):
        issues.append("Merge commit message detected (verify intent)")
    if msg.lower().startswith("chore") and len(msg) < 20:
        issues.append("Chore message is too vague")

    # Mild policy: if it doesn't include a verb-ish token, warn.
    if not re.search(r"\b(add|fix|feat|remove|update|refactor|improve|bug|hotfix|change)\b", msg, flags=re.IGNORECASE):
        issues.append("May be missing a clear action verb")

    if issues:
        return CommitMessageFinding(
            message=message,
            is_meaningful=False,
            issues=issues,
            heuristic_suggestion=heuristic_suggest_commit_message(msg),
        )
    return CommitMessageFinding(message=message, is_meaningful=True, issues=[], heuristic_suggestion=None)


def heuristic_suggest_commit_message(original: str) -> str:
    """
    Convert a vague message into a conventional-ish suggestion.
    """
    msg_clean = re.sub(r"\s+", " ", (original or "").strip())
    if not msg_clean:
        return "fix: update"

    prefix = "fix"
    if re.search(r"\b(feat|feature|implement)\b", msg_clean, flags=re.IGNORECASE):
        prefix = "feat"
    elif re.search(r"\b(refactor|improve|optimize|performance)\b", msg_clean, flags=re.IGNORECASE):
        prefix = "refactor"
    elif re.search(r"\b(hotfix|bug|broken)\b", msg_clean, flags=re.IGNORECASE):
        prefix = "fix"

    if ":" in msg_clean or "(" in msg_clean:
        return msg_clean[0].upper() + msg_clean[1:]
    return f"{prefix}: {msg_clean[0].upper() + msg_clean[1:]}"


async def llm_review_commit_messages(
    *,
    llm: LLMClient,
    branch: str,
    commit_messages: list[str],
) -> list[dict[str, Any]]:
    """
    Returns a stable JSON structure from the LLM, best-effort.

    Caller should treat failures as "no LLM suggestions".
    """
    try:
        prompt = commit_message_review_prompt(branch=branch, commit_messages=commit_messages)
        raw = await llm.chat_completion(messages=prompt, response_format="json_object")
        data = llm.parse_json_strict(raw) or {}
        commits = data.get("commits") or []
        out: list[dict[str, Any]] = []
        for c in commits:
            out.append(
                {
                    "original": c.get("original"),
                    "verdict": c.get("verdict"),
                    "issues": c.get("issues") or [],
                    "suggested_message": c.get("suggested_message"),
                }
            )
        return out
    except Exception:
        return []

