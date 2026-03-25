from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Iterable, Optional


@dataclass
class GitCommandResult:
    returncode: int
    stdout: str
    stderr: str


def run_git(args: list[str], *, cwd: str) -> GitCommandResult:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    return GitCommandResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def _configure_git_user(*, cwd: str, name: str, email: str) -> None:
    run_git(["config", "user.name", name], cwd=cwd)
    run_git(["config", "user.email", email], cwd=cwd)


def clone_repo_for_amend(
    *,
    clone_url: str,
    branch: str,
    expected_head_sha: str,
    git_user_name: str,
    git_user_email: str,
    commit_message: str,
) -> str:
    """
    Clone repo, verify HEAD matches, amend commit message, and return local branch path.
    Caller is responsible for pushing.
    """
    temp_parent = tempfile.mkdtemp(prefix="gitflow_guardian_")
    repo_dir = os.path.join(temp_parent, "repo")
    try:
        run_git(["clone", "--no-checkout", clone_url, repo_dir], cwd=os.getcwd())
        run_git(["fetch", "--all", "--tags"], cwd=repo_dir)
        run_git(["checkout", branch], cwd=repo_dir)

        head = run_git(["rev-parse", "HEAD"], cwd=repo_dir)
        if head.returncode != 0:
            raise RuntimeError(f"Failed to read HEAD: {head.stderr}")
        if head.stdout.strip() != expected_head_sha:
            raise RuntimeError(f"HEAD SHA mismatch: expected {expected_head_sha}, got {head.stdout.strip()}")

        status = run_git(["status", "--porcelain"], cwd=repo_dir)
        if status.returncode == 0 and status.stdout.strip():
            raise RuntimeError("Working tree is not clean; refusing to amend")

        _configure_git_user(cwd=repo_dir, name=git_user_name, email=git_user_email)

        amend = run_git(["commit", "--amend", "-m", commit_message], cwd=repo_dir)
        if amend.returncode != 0:
            raise RuntimeError(f"git commit --amend failed: {amend.stderr}")
        return repo_dir
    except Exception:
        shutil.rmtree(temp_parent, ignore_errors=True)
        raise


def push_branch_force(*, cwd: str, remote: str, branch: str) -> GitCommandResult:
    return run_git(["push", remote, f"{branch}:{branch}", "--force-with-lease"], cwd=cwd)

