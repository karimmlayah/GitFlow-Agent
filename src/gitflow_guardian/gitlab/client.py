from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

from ..config import settings


class GitLabAPIError(RuntimeError):
    pass


@dataclass(frozen=True)
class GitLabConfig:
    base_url: str
    private_token: str


class GitLabClient:
    """
    Small async wrapper around GitLab REST API.
    """

    def __init__(self, *, base_url: Optional[str] = None, private_token: Optional[str] = None, timeout_s: float = 30.0):
        self._cfg = GitLabConfig(
            base_url=base_url or settings.gitlab_api_base_url,
            private_token=private_token or settings.gitlab_private_token,
        )
        self._timeout = timeout_s

    def _headers(self) -> dict[str, str]:
        return {
            "PRIVATE-TOKEN": self._cfg.private_token,
            "Accept": "application/json",
        }

    async def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None, json: Any | None = None) -> Any:
        url = f"{self._cfg.base_url.rstrip('/')}/{path.lstrip('/')}"
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.request(method, url, headers=self._headers(), params=params, json=json)
        if resp.status_code >= 400:
            raise GitLabAPIError(f"GitLab API error {resp.status_code}: {resp.text[:500]}")
        if not resp.text:
            return None
        return resp.json()

    @retry(wait=wait_exponential(min=1, max=8), stop=stop_after_attempt(3))
    async def get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        return await self._request("GET", path, params=params)

    @retry(wait=wait_exponential(min=1, max=8), stop=stop_after_attempt(3))
    async def post(self, path: str, *, json: Any | None = None) -> Any:
        return await self._request("POST", path, json=json)

    @retry(wait=wait_exponential(min=1, max=8), stop=stop_after_attempt(3))
    async def put(self, path: str, *, json: Any | None = None) -> Any:
        return await self._request("PUT", path, json=json)

    async def create_merge_request_note(
        self,
        *,
        project_id: int,
        merge_request_iid: int,
        body: str,
        is_confidential: bool = False,
    ) -> Any:
        # GitLab "notes" API attaches as MR discussions.
        payload: dict[str, Any] = {
            "body": body,
            "confidential": is_confidential,
        }
        return await self.post(
            f"/projects/{project_id}/merge_requests/{merge_request_iid}/notes",
            json=payload,
        )

    async def get_merge_request(self, *, project_id: int, merge_request_iid: int) -> Any:
        return await self.get(f"/projects/{project_id}/merge_requests/{merge_request_iid}")

    async def get_merge_request_changes(self, *, project_id: int, merge_request_iid: int) -> Any:
        return await self.get(f"/projects/{project_id}/merge_requests/{merge_request_iid}/changes")

    async def get_merge_request_commits(self, *, project_id: int, merge_request_iid: int) -> Any:
        # Includes commit SHAs + messages.
        return await self.get(f"/projects/{project_id}/merge_requests/{merge_request_iid}/commits")

    async def get_project_default_branch(self, *, project_id: int) -> str:
        proj = await self.get(f"/projects/{project_id}")
        return str(proj.get("default_branch") or "")

    async def get_project(self, *, project_id: int) -> Any:
        return await self.get(f"/projects/{project_id}")

    async def compare(
        self,
        *,
        project_id: int,
        from_ref: str,
        to_ref: str,
    ) -> Any:
        # Compare uses `from` and `to` query params.
        return await self.get(
            f"/projects/{project_id}/repository/compare",
            params={"from": from_ref, "to": to_ref},
        )

    async def get_commit(self, *, project_id: int, sha: str) -> Any:
        return await self.get(f"/projects/{project_id}/repository/commits/{sha}")

    async def get_commit_diff(self, *, project_id: int, sha: str) -> str:
        # Returns raw diff text.
        url_path = f"/projects/{project_id}/repository/commits/{sha}/diff"
        # GitLab returns non-json for this endpoint.
        url = f"{self._cfg.base_url.rstrip('/')}/{url_path.lstrip('/')}"
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(url, headers=self._headers())
        if resp.status_code >= 400:
            raise GitLabAPIError(f"GitLab diff error {resp.status_code}: {resp.text[:500]}")
        return resp.text

    async def get_branch(self, *, project_id: int, branch: str) -> Any:
        return await self.get(f"/projects/{project_id}/repository/branches/{branch}")

    async def list_repository_tree(self, *, project_id: int, path: str = "", ref: str | None = None) -> Any:
        # Generic endpoint for shallow listing.
        params: dict[str, Any] = {"recursive": False}
        if path:
            params["path"] = path
        if ref:
            params["ref"] = ref
        return await self.get(f"/projects/{project_id}/repository/tree", params=params)

    async def get_project_members(self, *, project_id: int, all: bool = False, per_page: int = 100) -> list[Any]:
        # Example endpoint: GET /projects/:id/members/all?per_page=100
        # Returns paginated lists; for prototype we'll request first page only.
        tail = "members/all" if all else "members"
        res = await self.get(f"/projects/{project_id}/{tail}", params={"per_page": per_page})
        return list(res or [])

    async def get_repository_file_raw(
        self, *, project_id: int, file_path: str, ref: str
    ) -> str:
        # file_path should be URL/path-encoded by caller if necessary.
        url_path = f"/projects/{project_id}/repository/files/{file_path}/raw"
        url = f"{self._cfg.base_url.rstrip('/')}/{url_path.lstrip('/')}"
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(url, headers=self._headers(), params={"ref": ref})
        if resp.status_code >= 400:
            raise GitLabAPIError(f"GitLab file raw error {resp.status_code}: {resp.text[:200]}")
        return resp.text

    async def create_branch_from_ref(
        self,
        *,
        project_id: int,
        branch: str,
        ref: str,
    ) -> Any:
        # ref is a commit SHA or existing branch name.
        payload = {"branch": branch, "ref": ref}
        return await self.post(f"/projects/{project_id}/repository/branches", json=payload)

    async def create_commit_with_actions(
        self,
        *,
        project_id: int,
        branch: str,
        commit_message: str,
        actions: list[dict[str, Any]],
    ) -> Any:
        payload = {"branch": branch, "commit_message": commit_message, "actions": actions}
        return await self.post(f"/projects/{project_id}/repository/commits", json=payload)

    async def create_commit_comment(
        self,
        *,
        project_id: int,
        sha: str,
        body: str,
    ) -> Any:
        payload = {"note": body}
        # GitLab "commit comments" endpoint.
        return await self.post(f"/projects/{project_id}/repository/commits/{sha}/comments", json=payload)

    async def create_commit_status(
        self,
        *,
        project_id: int,
        sha: str,
        state: str,
        context: str,
        description: str,
        target_url: str | None = None,
    ) -> Any:
        """
        Sets a Commit Status for GitLab branch protection checks.

        Endpoint: POST /projects/:id/statuses/:sha
        """
        payload: dict[str, Any] = {
            "state": state,
            "context": context,
            "description": description,
        }
        if target_url:
            payload["target_url"] = target_url
        return await self.post(f"/projects/{project_id}/statuses/{sha}", json=payload)

