from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Dict, List, Optional

from ..utils.git import run_git


@dataclass(frozen=True)
class FileConflictParts:
    base: str
    ours: str
    theirs: str


@dataclass(frozen=True)
class MergeConflictResult:
    conflicted_files: List[str]
    parts_by_file: Dict[str, FileConflictParts]


@dataclass(frozen=True)
class ConflictSandbox:
    repo_dir: str
    result: MergeConflictResult


def _read_stage_content(*, repo_dir: str, stage: str, file_path: str) -> str:
    # Git conflict stages:
    # :1 = base/ancestor
    # :2 = ours
    # :3 = theirs
    # Works after an in-progress merge with conflicts.
    res = run_git(["show", f":{stage}:{file_path}"], cwd=repo_dir)
    if res.returncode == 0:
        return res.stdout
    # Fallback to current working tree content.
    full_path = os.path.join(repo_dir, file_path)
    if os.path.exists(full_path):
        with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    return ""


def create_conflict_sandbox(
    *,
    clone_url: str,
    source_branch: str,
    target_branch: str,
) -> ConflictSandbox:
    """
    Clone repo, checkout source_branch, then merge target_branch into it (no-commit).
    If conflicts exist, extract base/ours/theirs content per conflicted file.
    """
    temp_parent = tempfile.mkdtemp(prefix="gitflow_guardian_merge_")
    repo_dir = os.path.join(temp_parent, "repo")

    # Use a single clone into a non-existent repo_dir.
    run_git(["clone", "--no-checkout", clone_url, repo_dir], cwd=os.getcwd())
    run_git(["fetch", "--all", "--tags"], cwd=repo_dir)

    co = run_git(["checkout", source_branch], cwd=repo_dir)
    if co.returncode != 0:
        raise RuntimeError(f"Failed to checkout {source_branch}: {co.stderr}")

    # Merge target into source to create conflicts on the source branch.
    _ = run_git(["merge", "--no-commit", "--no-ff", target_branch], cwd=repo_dir)

    # Identify conflicted files.
    name_only = run_git(["diff", "--name-only", "--diff-filter=U"], cwd=repo_dir)
    if name_only.returncode != 0:
        raise RuntimeError(f"Failed to detect conflict files: {name_only.stderr}")
    conflicted = [l.strip() for l in name_only.stdout.splitlines() if l.strip()]
    if not conflicted:
        res = MergeConflictResult(conflicted_files=[], parts_by_file={})
        return ConflictSandbox(repo_dir=temp_dir, result=res)

    parts_by_file: Dict[str, FileConflictParts] = {}
    for fp in conflicted:
        base = _read_stage_content(repo_dir=repo_dir, stage="1", file_path=fp)
        ours = _read_stage_content(repo_dir=repo_dir, stage="2", file_path=fp)
        theirs = _read_stage_content(repo_dir=repo_dir, stage="3", file_path=fp)
        parts_by_file[fp] = FileConflictParts(base=base, ours=ours, theirs=theirs)

    res = MergeConflictResult(conflicted_files=conflicted, parts_by_file=parts_by_file)
    return ConflictSandbox(repo_dir=repo_dir, result=res)


def analyze_conflicts_in_repo(
    *,
    clone_url: str,
    source_branch: str,
    target_branch: str,
) -> MergeConflictResult:
    sandbox = create_conflict_sandbox(
        clone_url=clone_url,
        source_branch=source_branch,
        target_branch=target_branch,
    )
    try:
        return sandbox.result
    finally:
        shutil.rmtree(sandbox.repo_dir, ignore_errors=True)

