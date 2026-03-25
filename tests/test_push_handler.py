from __future__ import annotations

import json
from typing import Any

import pytest

from gitflow_guardian.config import settings
from gitflow_guardian.handlers.push_handler import PushHandler
from gitflow_guardian.models import WebhookEnvelope


class FakeGitLabClient:
    def __init__(self):
        self.commit_comments: list[dict[str, Any]] = []

    async def get_project_default_branch(self, *, project_id: int) -> str:
        return "main"

    async def compare(self, *, project_id: int, from_ref: str, to_ref: str) -> Any:
        return {"diffs": [{"diff": "TODO: fix\nFIXME: investigate\n"}]}

    async def create_commit_comment(self, *, project_id: int, sha: str, body: str) -> Any:
        self.commit_comments.append({"project_id": project_id, "sha": sha, "body": body})
        return {"id": len(self.commit_comments)}

    async def create_branch_from_ref(self, *, project_id: int, branch: str, ref: str) -> Any:
        return {"name": branch}

    async def get_project(self, *, project_id: int) -> Any:
        return {"default_branch": "main", "http_url_to_repo": "/tmp/repo", "ssh_url_to_repo": "/tmp/repo"}


class FakeLLMClient:
    def parse_json_strict(self, raw: str) -> Any:
        return json.loads(raw)

    async def chat_completion(self, *, messages: list[dict[str, Any]], response_format: str | None = None) -> str:
        content = " ".join(m.get("content", "") for m in messages)
        if "Review commit messages" in content:
            return json.dumps(
                {
                    "verdict": "warn",
                    "commits": [
                        {
                            "original": "update",
                            "verdict": "improve",
                            "issues": ["placeholder-like message"],
                            "suggested_message": "fix(demo): improve commit message",
                        }
                    ],
                }
            )
        if "Suggest a better branch name" in content:
            return json.dumps({"suggested_branch": "feature/demo-branch", "reason": "convention"})
        return "{}"


@pytest.mark.asyncio
async def test_push_handler_posts_commit_comment_for_default_branch_and_todo():
    # Gating flags: keep demo safe in tests.
    settings.auto_branch_create = False
    settings.auto_commit_amend = False

    gitlab = FakeGitLabClient()
    llm = FakeLLMClient()
    handler = PushHandler(gitlab=gitlab, llm=llm)

    payload = {
        "object_kind": "push",
        "project_id": 1,
        "before": "a",
        "after": "b",
        "ref": "refs/heads/main",
        "commits": [{"id": "sha1", "message": "update"}],
    }
    envelope = WebhookEnvelope.model_validate(payload)
    await handler.handle(envelope, headers={"X-Gitlab-Event": "Push Hook"}, payload=payload)

    assert len(gitlab.commit_comments) == 1
    assert gitlab.commit_comments[0]["sha"] == "sha1"
    assert "push validation report" in gitlab.commit_comments[0]["body"].lower()

