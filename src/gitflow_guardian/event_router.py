from __future__ import annotations

from typing import Any

from .models import WebhookEnvelope, normalize_event_kind


class EventRouter:
    """
    Routes GitLab webhook payloads to the appropriate handler.

    Note: the full idempotency + handlers are implemented in later plan steps.
    """

    def __init__(self, push_handler: Any, mr_handler: Any):
        self._push_handler = push_handler
        self._mr_handler = mr_handler

    async def route(self, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        envelope = WebhookEnvelope.model_validate(payload)
        kind = normalize_event_kind(headers, payload)
        if kind == "push":
            outcome = await self._push_handler.handle(envelope, headers=headers, payload=payload)
            return {"kind": kind, "outcome": outcome}
        elif kind == "merge_request":
            outcome = await self._mr_handler.handle(envelope, headers=headers, payload=payload)
            return {"kind": kind, "outcome": outcome}
        return {"kind": kind or "unknown", "outcome": {"skipped": True, "reason": "Unknown event kind"}}

