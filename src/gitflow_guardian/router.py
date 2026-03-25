from __future__ import annotations

from typing import Any

from .handlers.mr_handler import MRHandler
from .handlers.push_handler import PushHandler
from .models import WebhookEnvelope, normalize_event_kind


class WebhookRouter:
    """
    Routes incoming GitLab webhook payloads to the correct handler.
    """

    def __init__(self, *, push_handler: PushHandler, mr_handler: MRHandler):
        self._push_handler = push_handler
        self._mr_handler = mr_handler

    async def route(self, *, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        envelope = WebhookEnvelope.model_validate(payload)
        kind = normalize_event_kind(headers, payload)
        if kind == "push":
            outcome = await self._push_handler.handle(envelope, headers=headers, payload=payload)
            return {"kind": kind, "outcome": outcome}
        if kind == "merge_request":
            outcome = await self._mr_handler.handle(envelope, headers=headers, payload=payload)
            return {"kind": kind, "outcome": outcome}
        return {"kind": kind or "unknown", "outcome": {"skipped": True, "reason": "unknown_event_kind"}}

