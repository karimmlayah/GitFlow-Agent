from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Any, Dict, List

from ..config import settings
from ..handlers.mr_handler import MRHandler
from ..handlers.push_handler import PushHandler
from ..models import WebhookEnvelope


def _run(cmd: list[str], cwd: str) -> None:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{proc.stderr}")


@dataclass
class _FakeGitLabProject:
    default_branch: str
    http_url_to_repo: str


class FakeGitLabClient:
    def __init__(self, *, repo_dir: str):
        self._repo_dir = repo_dir
        self.notes: list[dict[str, Any]] = []
        self.commit_comments: list[dict[str, Any]] = []

    async def get_project_default_branch(self, *, project_id: int) -> str:
        return "main"

    async def compare(self, *, project_id: int, from_ref: str, to_ref: str) -> dict[str, Any]:
        # Provide a TODO/debug hint regardless of actual diff.
        return {
            "diffs": [
                {
                    "diff": "TODO: clean up this implementation\nFIXME: investigate edge case\n",
                }
            ]
        }

    async def create_commit_comment(self, *, project_id: int, sha: str, body: str) -> Any:
        self.commit_comments.append({"project_id": project_id, "sha": sha, "body": body})
        return {"id": len(self.commit_comments)}

    async def create_branch_from_ref(self, *, project_id: int, branch: str, ref: str) -> Any:
        return {"name": branch, "ref": ref}

    async def get_project(self, *, project_id: int) -> dict[str, Any]:
        return {"default_branch": "main", "http_url_to_repo": self._repo_dir, "ssh_url_to_repo": self._repo_dir}

    async def get_merge_request(self, *, project_id: int, merge_request_iid: int) -> dict[str, Any]:
        return {
            "iid": merge_request_iid,
            "title": "Demo MR",
            "description": "Demonstrate conflict + risk scan.",
            "source_branch": "feature/demo",
            "target_branch": "main",
            "detailed_merge_status": "conflicts",
            "merge_status": "cannot_be_merged",
        }

    async def get_merge_request_changes(self, *, project_id: int, merge_request_iid: int) -> dict[str, Any]:
        return {
            "changes": [
                {
                    "new_path": "app.py",
                    "diff": "def f():\n    # TODO: fix\n    return 'x'\n",
                }
            ]
        }

    async def create_merge_request_note(
        self, *, project_id: int, merge_request_iid: int, body: str, is_confidential: bool = False
    ) -> Any:
        self.notes.append({"project_id": project_id, "merge_request_iid": merge_request_iid, "body": body})
        return {"id": len(self.notes)}

    async def get_repository_file_raw(self, *, project_id: int, file_path: str, ref: str) -> str:
        return ""

    async def get_project_members(self, *, project_id: int, all: bool = False, per_page: int = 100) -> list[Any]:
        return [{"username": "alice"}, {"username": "bob"}, {"username": "carol"}]

    async def create_commit_with_actions(
        self, *, project_id: int, branch: str, commit_message: str, actions: list[dict[str, Any]]
    ) -> Any:
        # No-op for demo.
        return {"id": 0}


class FakeLLMClient:
    def parse_json_strict(self, raw: str) -> Any:
        return json.loads(raw)

    async def chat_completion(self, *, messages: list[dict[str, Any]], response_format: str | None = None) -> str:
        # Decide which prompt we are answering by looking at the user content.
        content = " ".join(m.get("content", "") for m in messages)
        if "Review commit messages" in content or "commit_messages" in content:
            # Always suggest a conventional improvement.
            # Extract the first commit message heuristically.
            m = re.search(r"commit_messages.*\\[(.*?)\\]", content, flags=re.DOTALL)
            return json.dumps(
                {
                    "verdict": "warn",
                    "commits": [
                        {
                            "original": "update",
                            "verdict": "improve",
                            "issues": ["Placeholder-like message"],
                            "suggested_message": "fix(demo): improve commit message",
                        }
                    ],
                }
            )
        if "Suggest a better branch name" in content:
            return json.dumps({"suggested_branch": "feature/demo-branch", "reason": "Conforms to conventions"})
        if "Summarize what the merge request does" in content:
            return json.dumps({"summary": "This MR updates `app.py` and introduces conflict-prone changes.", "key_changes": ["Update app.py"]})
        if "Detect risky patterns" in content:
            return json.dumps({"risk_level": "medium", "risks": ["Potential TODO/debug remnants"], "suggestions": ["Run tests before merge"]})
        if "merge-conflict guidance" in content or "merge sandbox may not be available" in content:
            return json.dumps(
                {
                    "guidance": "Conflicts detected. Prefer the version that keeps both features: verify business logic branches and run unit tests after resolving markers.",
                    "per_file_recommendations": [{"file": "app.py", "recommendation": "Combine the behavior from both branches; keep the final TODO/FIXME removed and ensure function output semantics match target branch."}],
                }
            )
        # Conflict resolution prompt: return empty JSON -> resolver falls back to ours.
        return "{}"


def _create_conflict_repo() -> str:
    repo_dir = tempfile.mkdtemp(prefix="gitflow_guardian_demo_repo_")
    _run(["git", "init"], cwd=repo_dir)
    _run(["git", "config", "user.name", "demo"], cwd=repo_dir)
    _run(["git", "config", "user.email", "demo@example.com"], cwd=repo_dir)

    main_file = os.path.join(repo_dir, "app.py")
    with open(main_file, "w", encoding="utf-8") as f:
        f.write("def f():\n    return 'main'\n")

    _run(["git", "add", "app.py"], cwd=repo_dir)
    _run(["git", "commit", "-m", "feat(demo): initial"], cwd=repo_dir)

    # Ensure branch name main
    _run(["git", "branch", "-M", "main"], cwd=repo_dir)

    # Create feature branch and diverge.
    _run(["git", "checkout", "-b", "feature/demo"], cwd=repo_dir)
    with open(main_file, "w", encoding="utf-8") as f:
        f.write("def f():\n    return 'feature'\n# TODO: fix conflict\n")
    _run(["git", "add", "app.py"], cwd=repo_dir)
    _run(["git", "commit", "-m", "update"], cwd=repo_dir)

    # Update main differently to force a conflict.
    _run(["git", "checkout", "main"], cwd=repo_dir)
    with open(main_file, "w", encoding="utf-8") as f:
        f.write("def f():\n    return 'main'\n# FIXME: handle merge\n")
    _run(["git", "add", "app.py"], cwd=repo_dir)
    _run(["git", "commit", "-m", "chore: main change"], cwd=repo_dir)

    return repo_dir


async def main() -> None:
    # Demo disables auto writes so it can run safely.
    settings.auto_branch_create = False
    settings.auto_commit_amend = False
    settings.auto_conflict_resolve = False
    settings.auto_test_generate = False

    git_available = shutil.which("git") is not None
    if git_available:
        repo_dir = _create_conflict_repo()
    else:
        repo_dir = tempfile.mkdtemp(prefix="gitflow_guardian_demo_repo_")
    try:
        gitlab = FakeGitLabClient(repo_dir=repo_dir)
        llm = FakeLLMClient()

        push_handler = PushHandler(gitlab=gitlab, llm=llm)
        mr_handler = MRHandler(gitlab=gitlab, llm=llm)

        # 1) Demo scenario: push to main with bad commit message.
        push_payload = {
            "object_kind": "push",
            "project_id": 123,
            "before": None,
            "after": None,
            "ref": "refs/heads/main",
            "commits": [{"id": None, "message": "update"}],
        }

        if git_available:
            # Use the actual repo HEAD SHA so the commit-amend sandbox can validate it.
            head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()
            prev_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD~1"],
                cwd=repo_dir,
                text=True,
            ).strip()
        else:
            head_sha = "after-sha"
            prev_sha = "before-sha"

        push_payload["before"] = prev_sha
        push_payload["after"] = head_sha
        push_payload["commits"][0]["id"] = head_sha

        push_env = WebhookEnvelope.model_validate(push_payload)
        await push_handler.handle(push_env, headers={"X-Gitlab-Event": "Push Hook"}, payload=push_payload)

        print("\n--- Push validation feedback ---")
        for c in gitlab.commit_comments:
            print(f"Commit comment for {c['sha']}:\n{c['body']}\n")

        # 2) Demo scenario: MR open + summary + risk scan + conflict suggestion.
        mr_payload = {
            "object_kind": "merge_request",
            "project_id": 123,
            "object_attributes": {
                "action": "open",
                "iid": 1,
                "source_branch": "feature/demo",
                "target_branch": "main",
                "title": "Demo MR",
                "description": "Demonstrate conflict + risk scan.",
            },
        }
        mr_env = WebhookEnvelope.model_validate(mr_payload)
        await mr_handler.handle(mr_env, headers={"X-Gitlab-Event": "Merge Request Hook"}, payload=mr_payload)

        print("\n--- MR assistant feedback ---")
        for n in gitlab.notes:
            print(f"MR note (iid={n['merge_request_iid']}):\n{n['body']}\n")
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())

