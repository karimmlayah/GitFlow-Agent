from __future__ import annotations

import re
from typing import Any, Optional

from ..ai.llm_client import LLMClient
from ..ai.prompts import branch_name_suggestion_prompt
from ..config import settings
from ..gitlab.client import GitLabClient, GitLabAPIError
from ..models import WebhookEnvelope
from ..rules.branch_naming import is_allowed_prefix, suggest_branch_name as suggest_branch_name_rule
from ..rules.commit_rules import heuristic_check_commit_message, llm_review_commit_messages
from ..rules.todo_detector import detect_todo_debug
from ..rules.secret_detector import detect_secrets
from ..utils.git import clone_repo_for_amend, push_branch_force
from ..utils.text import slugify, smart_truncate


_DEFAULT_PROHIBITED_BRANCHES = {"main", "master"}


def _extract_branch_from_ref(ref: str | None) -> str | None:
    if not ref:
        return None
    m = re.match(r"refs/heads/(.+)$", ref)
    return m.group(1) if m else ref


class PushHandler:
    def __init__(self, *, gitlab: GitLabClient | None = None, llm: LLMClient | None = None):
        self._gitlab = gitlab or GitLabClient()
        self._llm = llm or LLMClient()

    async def handle(self, envelope: WebhookEnvelope, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        project_id = envelope.project_id
        if not project_id:
            # Without project context we can't post feedback.
            return {"skipped": True, "reason": "missing project_id"}

        branch = _extract_branch_from_ref(envelope.ref) or ""
        default_branch = ""
        try:
            default_branch = await self._gitlab.get_project_default_branch(project_id=project_id)
        except GitLabAPIError:
            default_branch = "main"

        commit_objs = envelope.commits or payload.get("commits") or []
        commit_messages = [str(c.get("message") or "") for c in commit_objs]
        commit_shas = [str(c.get("id") or c.get("sha") or "") for c in commit_objs]

        # Diff scan for TODO/debug code (best effort).
        diff_text = ""
        diff_hits: list[str] = []
        if envelope.before and envelope.after:
            try:
                compare = await self._gitlab.compare(
                    project_id=project_id,
                    from_ref=envelope.before,
                    to_ref=envelope.after,
                )
                # GitLab compares often return a `diffs` list; each diff may have `diff`.
                diffs = compare.get("diffs") or []
                diff_text = "\n".join(str(d.get("diff") or "") for d in diffs if d.get("diff"))[:100_000]
                if diff_text:
                    diff_text = smart_truncate(diff_text, max_chars=60_000)
                    diff_hits = detect_todo_debug(diff_text)
            except Exception:
                # Keep push handler resilient; do not fail webhook requests.
                diff_hits = []

        # Best-effort secret detection from diff + commit messages (heuristic only).
        secret_hits = detect_secrets(
            text=diff_text + "\n" + "\n".join(commit_messages),
        ).hits

        prohibited_default = branch in _DEFAULT_PROHIBITED_BRANCHES or (default_branch and branch == default_branch)
        # Branch suggestion is based on commit intent.
        branch_issue_parts: list[str] = []
        suggested_branch: Optional[str] = None

        if prohibited_default and branch:
            branch_issue_parts.append(f"Push to protected default branch '{branch}'")

            # Suggest a feature-like branch name.
            suggested_branch = await self._suggest_branch_name(
                current_branch=branch,
                commit_messages=commit_messages,
            )

            # Best-effort auto-create (gated).
            if settings.auto_branch_create and suggested_branch and branch:
                try:
                    await self._gitlab.create_branch_from_ref(
                        project_id=project_id,
                        branch=suggested_branch,
                        ref=str(envelope.after or payload.get("after") or ""),
                    )
                    # Optionally notify.
                except Exception:
                    # Auto-create can fail if permissions or branch protected rules block it.
                    suggested_branch = None

        # Enforce branch naming conventions (separate from default-branch policy).
        if branch and not is_allowed_prefix(branch):
            branch_issue_parts.append(
                f"Branch name '{branch}' does not match conventions (feature/*, bugfix/*, hotfix/*)"
            )
            if not suggested_branch or not is_allowed_prefix(suggested_branch):
                suggested_branch = suggest_branch_name_rule(
                    current_branch=branch,
                    commit_messages=commit_messages,
                )
                if settings.auto_branch_create and suggested_branch:
                    try:
                        await self._gitlab.create_branch_from_ref(
                            project_id=project_id,
                            branch=suggested_branch,
                            ref=str(envelope.after or payload.get("after") or ""),
                        )
                    except Exception:
                        suggested_branch = None

        branch_issue = "; ".join(branch_issue_parts) if branch_issue_parts else None

        # Commit message quality review.
        commit_review: list[dict[str, Any]] = []
        heuristic_issues: list[str] = []
        for msg in commit_messages:
            finding = heuristic_check_commit_message(msg)
            if not finding.is_meaningful:
                heuristic_issues.extend(finding.issues)

        if commit_messages:
            commit_review = await llm_review_commit_messages(
                llm=self._llm,
                branch=branch or default_branch or "branch",
                commit_messages=commit_messages,
            )

        # TODO/debug scan summary
        todos_or_debug = diff_hits

        # Decide what to post.
        if (
            not branch_issue
            and not heuristic_issues
            and not todos_or_debug
            and not commit_review
            and not secret_hits
        ):
            return {
                "skipped": True,
                "reason": "no findings",
                "branch": branch,
            }

        # Risk level for CI gating.
        if secret_hits:
            risk_level = "high"
        elif branch_issue or heuristic_issues or todos_or_debug:
            risk_level = "medium"
        else:
            risk_level = "low"

        if risk_level == "high":
            ci_state = "failed"
        elif risk_level == "medium":
            ci_state = "failed" if settings.ci_block_on_medium else "pending"
        else:
            ci_state = "success"

        # Update GitLab commit status (best effort) for branch protection.
        try:
            sha_target = commit_shas[0] or str(envelope.after or payload.get("after") or "")
            if sha_target:
                await self._gitlab.create_commit_status(
                    project_id=project_id,
                    sha=sha_target,
                    state=ci_state,
                    context=settings.ci_commit_status_context,
                    description=f"GitFlow Guardian push validation: {risk_level}",
                    target_url=settings.ci_status_target_url or None,
                )
        except Exception:
            pass

        lines: list[str] = []
        lines.append("GitFlow Guardian: push validation report")
        lines.append("")

        if branch_issue:
            lines.append(f"- {branch_issue}")
            if suggested_branch:
                lines.append(f"- Suggested branch: `{suggested_branch}`")
                lines.append("- Consider moving these changes to that branch before opening an MR.")
            else:
                lines.append("- Consider creating a `feature/*` or `bugfix/*` branch and pushing there.")

        if heuristic_issues:
            lines.append("")
            lines.append("- Commit message quality warnings:")
            for issue in sorted(set(heuristic_issues))[:10]:
                lines.append(f"  - {issue}")

        if commit_review:
            improved = [c for c in commit_review if c.get("verdict") == "improve" and c.get("suggested_message")]
            if improved:
                lines.append("")
                lines.append("- LLM suggestions:")
                for c in improved[:3]:
                    orig = c.get("original", "")
                    sug = c.get("suggested_message", "")
                    if sug:
                        lines.append(f"  - `{orig}` -> `{sug}`")

        if todos_or_debug:
            lines.append("")
            lines.append("- Potential TODO/debug code detected in this push:")
            for label in sorted(set(todos_or_debug)):
                lines.append(f"  - {label}")

        if secret_hits:
            lines.append("")
            lines.append("- Potential secrets/API keys detected (heuristic):")
            for h in secret_hits[:8]:
                lines.append(f"  - {h}")

        body = "\n".join(lines)

        # Post feedback as commit comments (best effort). If commit comments fail, ignore.
        comment_posted = False
        post_shas = [sha for sha in commit_shas if sha]
        comment_targets = post_shas[: min(5, len(post_shas))]
        for sha in comment_targets:
            try:
                await self._gitlab.create_commit_comment(project_id=project_id, sha=sha, body=body)
                comment_posted = True
            except Exception:
                # Fallback: do nothing. Pushing should not fail because commenting failed.
                continue

        # Optional: commit message rewrite (unsafe). Kept for experimentation; default is off.
        if (
            settings.auto_commit_amend
            and len(commit_messages) == 1
            and commit_review
            and commit_review[0].get("suggested_message")
            and commit_shas
            and commit_shas[0]
            and envelope.ref
        ):
            attempted_amend = True
            suggested_msg = str(commit_review[0]["suggested_message"])
            target_sha = commit_shas[0]
            try:
                project = await self._gitlab.get_project(project_id=project_id)
                repo_url = project.get("http_url_to_repo") or project.get("ssh_url_to_repo")
                if not repo_url:
                    raise RuntimeError("Could not determine repo URL for amend.")
                if str(repo_url).startswith("http"):
                    auth_url = self._with_token_in_url(str(repo_url))
                else:
                    auth_url = str(repo_url)
                await self._amend_and_force_push(
                    clone_url=auth_url,
                    branch=branch,
                    expected_head_sha=target_sha,
                    commit_message=suggested_msg,
                )
            except Exception:
                # We already posted a note; for prototype keep it quiet.
                pass
        else:
            attempted_amend = False

        return {
            "branch": branch,
            "default_branch": default_branch,
            "branch_issue": branch_issue,
            "suggested_branch": suggested_branch,
            "commit_messages_count": len(commit_messages),
            "heuristic_commit_issues": sorted(set(heuristic_issues)),
            "llm_commit_review": commit_review,
            "todo_debug_hits": sorted(set(todos_or_debug)),
            "posted_commit_comments": comment_posted,
            "auto_commit_amend_attempted": attempted_amend,
        }

    def _with_token_in_url(self, repo_http_url: str) -> str:
        # Most GitLab deployments accept PAT/Private-Token via oauth2 username.
        # Private token is used only for prototype; in production you may use deploy tokens.
        token = settings.gitlab_private_token
        # repo_http_url like https://gitlab.com/group/proj.git
        return re.sub(r"^https://", f"https://oauth2:{token}@", repo_http_url)

    async def _suggest_branch_name(self, *, current_branch: str, commit_messages: list[str]) -> Optional[str]:
        # First: heuristic.
        suggestion = self._heuristic_branch_name(current_branch=current_branch, commit_messages=commit_messages)

        # Second: LLM if possible.
        try:
            prompt = branch_name_suggestion_prompt(current_branch=current_branch, commits=commit_messages)
            raw = await self._llm.chat_completion(messages=prompt, response_format="json_object")
            data = self._llm.parse_json_strict(raw)
            sb = data.get("suggested_branch")
            if isinstance(sb, str) and sb.strip():
                sb_norm_raw = sb.strip().lower()
                if not sb_norm_raw.startswith(("feature/", "bugfix/", "hotfix/")):
                    sb_norm_raw = f"feature/{sb_norm_raw}"
                prefix, rest = sb_norm_raw.split("/", 1)
                rest_slug = slugify(rest, max_len=70)
                return f"{prefix}/{rest_slug}"
        except Exception:
            return suggestion

        return suggestion

    def _heuristic_branch_name(self, *, current_branch: str, commit_messages: list[str]) -> str:
        haystack = " ".join(commit_messages).lower()
        if re.search(r"\b(bug|fix|broken)\b", haystack):
            prefix = "bugfix"
        elif re.search(r"\b(hotfix)\b", haystack):
            prefix = "hotfix"
        else:
            prefix = "feature"
        seed = current_branch or "changes"
        # Remove slashes for slug seed.
        seed = seed.replace("/", "-")
        return f"{prefix}/{slugify(seed, max_len=40)}"

    async def _amend_and_force_push(
        self,
        *,
        clone_url: str,
        branch: str,
        expected_head_sha: str,
        commit_message: str,
    ) -> None:
        # This is intentionally best-effort; in production you may use CI runners with proper credentials.
        import shutil

        temp_dir = clone_repo_for_amend(
            clone_url=clone_url,
            branch=branch,
            expected_head_sha=expected_head_sha,
            git_user_name="gitflow-guardian",
            git_user_email="gitflow-guardian@example.com",
            commit_message=commit_message,
        )
        try:
            res = push_branch_force(cwd=temp_dir, remote="origin", branch=branch)
            if res.returncode != 0:
                raise RuntimeError(f"git push failed: {res.stderr}")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

