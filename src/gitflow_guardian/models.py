from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class WebhookEnvelope(BaseModel):
    model_config = {"extra": "ignore"}

    object_kind: str = Field(..., description="GitLab webhook object_kind")
    project_id: Optional[int] = None
    before: Optional[str] = None
    after: Optional[str] = None
    ref: Optional[str] = None
    user_id: Optional[int] = None
    user_name: Optional[str] = None
    user_email: Optional[str] = None
    commits: list[dict[str, Any]] = Field(default_factory=list)
    # For merge request events
    object_attributes: Optional[dict[str, Any]] = None
    merge_request: Optional[dict[str, Any]] = None


EventKind = Literal["push", "merge_request"]


def normalize_event_kind(headers: dict[str, str], payload: dict[str, Any]) -> Optional[EventKind]:
    kind = (headers.get("x-gitlab-event") or headers.get("X-Gitlab-Event") or "").lower()
    if "push" in kind:
        return "push"
    if "merge request" in kind:
        return "merge_request"
    object_kind = str(payload.get("object_kind") or "").lower()
    if object_kind == "push":
        return "push"
    if object_kind == "merge_request":
        return "merge_request"
    return None

