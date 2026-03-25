from __future__ import annotations

from typing import Any

import pytest

from gitflow_guardian.router import WebhookRouter
from gitflow_guardian.models import WebhookEnvelope


class _Push:
    def __init__(self):
        self.called = False

    async def handle(self, envelope: WebhookEnvelope, headers: dict[str, str], payload: dict[str, Any]) -> None:
        self.called = True


class _MR:
    def __init__(self):
        self.called = False

    async def handle(self, envelope: WebhookEnvelope, headers: dict[str, str], payload: dict[str, Any]) -> None:
        self.called = True


@pytest.mark.asyncio
async def test_event_router_routes_push():
    push = _Push()
    mr = _MR()
    router = WebhookRouter(push_handler=push, mr_handler=mr)

    payload = {"object_kind": "push", "project_id": 1, "ref": "refs/heads/main", "before": "a", "after": "b", "commits": []}
    await router.route(headers={"X-Gitlab-Event": "Push Hook"}, payload=payload)

    assert push.called is True
    assert mr.called is False


@pytest.mark.asyncio
async def test_event_router_routes_merge_request():
    push = _Push()
    mr = _MR()
    router = WebhookRouter(push_handler=push, mr_handler=mr)

    payload = {"object_kind": "merge_request", "project_id": 1, "object_attributes": {"action": "open", "iid": 1}}
    await router.route(headers={"X-Gitlab-Event": "Merge Request Hook"}, payload=payload)

    assert push.called is False
    assert mr.called is True

