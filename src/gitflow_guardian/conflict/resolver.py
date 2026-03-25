from __future__ import annotations

import os
from typing import Any, Dict, Optional

from ..ai.llm_client import LLMClient
from ..utils.git import run_git
from .merge_sandbox import ConflictSandbox, FileConflictParts, MergeConflictResult


_CONFLICT_RESOLUTION_SYSTEM = (
    "You are a senior software engineer resolving merge conflicts. "
    "You must return JSON only (no markdown)."
)


def _conflict_resolution_prompt(*, file_path: str, parts: FileConflictParts) -> list[dict[str, Any]]:
    user = {
        "task": "Resolve the merge conflict by selecting and combining the correct logic from ours and theirs. "
        "Remove all conflict markers and output valid final file content.",
        "file_path": file_path,
        "base": parts.base,
        "ours": parts.ours,
        "theirs": parts.theirs,
        "output_schema": {
            "resolved_content": "string",
            "brief_explanation": "string",
        },
    }
    return [{"role": "system", "content": _CONFLICT_RESOLUTION_SYSTEM}, {"role": "user", "content": str(user)}]


async def resolve_conflicts_with_llm(
    *,
    sandbox: ConflictSandbox,
    llm: LLMClient,
) -> dict[str, Any]:
    """
    Returns:
      { resolved_files: {path: resolved_content}, explanations: [..] }
    """
    resolved_files: Dict[str, str] = {}
    explanations: list[str] = []

    # Best effort; keep concurrency limited.
    for fp in sandbox.result.conflicted_files:
        parts = sandbox.result.parts_by_file.get(fp)
        if not parts:
            continue
        try:
            prompt = _conflict_resolution_prompt(file_path=fp, parts=parts)
            raw = await llm.chat_completion(messages=prompt, response_format="json_object")
            data = llm.parse_json_strict(raw) or {}
            content = str(data.get("resolved_content") or "")
            expl = str(data.get("brief_explanation") or "")
            if content.strip():
                resolved_files[fp] = content
                if expl:
                    explanations.append(f"{fp}: {expl}")
                continue
        except Exception:
            pass

        # Fallback: choose ours (prototype safety).
        resolved_files[fp] = parts.ours
        explanations.append(f"{fp}: fallback to 'ours'")

    return {"resolved_files": resolved_files, "explanations": explanations}


def apply_resolutions_and_commit(
    *,
    sandbox: ConflictSandbox,
    resolved_files: dict[str, str],
    commit_message: str,
) -> None:
    repo_dir = sandbox.repo_dir
    for fp, content in resolved_files.items():
        full = os.path.join(repo_dir, fp)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(content)

    # Add conflicted paths.
    run_git(["add", *list(resolved_files.keys())], cwd=repo_dir)
    res = run_git(["commit", "-m", commit_message], cwd=repo_dir)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to commit resolved conflicts: {res.stderr}")


def push_resolved_commit(*, sandbox: ConflictSandbox, source_branch: str, remote: str = "origin") -> None:
    # Normal push is enough because we're committing on top of the branch.
    run_git(["push", remote, source_branch], cwd=sandbox.repo_dir)

