from __future__ import annotations

from typing import Any


def commit_message_review_prompt(*, branch: str, commit_messages: list[str]) -> list[dict[str, Any]]:
    """
    Ask the LLM to evaluate commit message quality and propose improved messages.
    Output must be JSON with a stable schema.
    """
    system = (
        "You are a senior engineering code reviewer for Git workflow hygiene. "
        "You must respond with JSON only (no markdown)."
    )
    user = {
        "task": "Review commit messages for clarity and usefulness.",
        "rules": [
            "Commit messages should be specific, not placeholders (e.g., 'update', 'fix', 'wip').",
            "Prefer a Conventional Commits-ish structure like 'feat(scope): ...' or 'fix(scope): ...'.",
            "If multiple commits are provided, evaluate each message.",
        ],
        "branch": branch,
        "commit_messages": commit_messages,
        "output_schema": {
            "verdict": "allow|warn|block",
            "commits": [
                {
                    "original": "string",
                    "verdict": "ok|improve",
                    "issues": ["string"],
                    "suggested_message": "string"
                }
            ]
        },
    }
    return [{"role": "system", "content": system}, {"role": "user", "content": str(user)}]


def branch_name_suggestion_prompt(*, current_branch: str, commits: list[str]) -> list[dict[str, Any]]:
    system = (
        "You are a senior engineering coach for Git branch naming. "
        "Respond with JSON only (no markdown)."
    )
    user = {
        "task": "Suggest a better branch name following these conventions: feature/*, bugfix/*, hotfix/*.",
        "rules": [
            "Use a meaningful prefix based on commit intent (fix/bug -> bugfix or hotfix).",
            "Branch name must be lowercase with dashes; avoid spaces and underscores.",
            "Include 3-7 words max."
        ],
        "current_branch": current_branch,
        "commits": commits,
        "output_schema": {
            "suggested_branch": "string",
            "reason": "string"
        },
    }
    return [{"role": "system", "content": system}, {"role": "user", "content": str(user)}]


def mr_risk_scan_prompt(*, mr_summary: str, changed_files: list[str]) -> list[dict[str, Any]]:
    system = "You are a pragmatic senior engineer performing a risk scan. Respond with JSON only."
    user = {
        "task": "Detect risky patterns likely to cause merge conflicts, security issues, or production breakage.",
        "mr_summary": mr_summary,
        "changed_files": changed_files,
        "output_schema": {
            "risk_level": "low|medium|high",
            "risks": ["string"],
            "suggestions": ["string"],
        },
    }
    return [{"role": "system", "content": system}, {"role": "user", "content": str(user)}]


def mr_summary_prompt(*, title: str, description: str, changed_files: list[str]) -> list[dict[str, Any]]:
    system = (
        "You are a senior engineer writing concise, developer-friendly MR summaries. "
        "Respond with JSON only (no markdown)."
    )
    user = {
        "task": "Summarize what the merge request does and list the main behavioral changes.",
        "title": title,
        "description": description,
        "changed_files": changed_files,
        "output_schema": {
            "summary": "string",
            "key_changes": ["string"],
        },
    }
    return [{"role": "system", "content": system}, {"role": "user", "content": str(user)}]


def conflict_guidance_prompt(*, mr_summary: str, changed_files: list[str], diff_text: str) -> list[dict[str, Any]]:
    system = (
        "You are a senior engineer writing pragmatic merge-conflict guidance for developers. "
        "Respond with JSON only (no markdown)."
    )
    user = {
        "task": "Merge conflicts were detected, but the merge sandbox may not be available. "
        "Provide high-level resolution guidance based on the MR context and diff text.",
        "mr_summary": mr_summary,
        "changed_files": changed_files,
        "diff_text_excerpt": diff_text,
        "output_schema": {
            "guidance": "string",
            "per_file_recommendations": [{"file": "string", "recommendation": "string"}],
        },
    }
    return [{"role": "system", "content": system}, {"role": "user", "content": str(user)}]

