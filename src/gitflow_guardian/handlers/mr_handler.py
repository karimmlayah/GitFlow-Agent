from __future__ import annotations

import re
from typing import Any, Optional

from ..ai.llm_client import LLMClient
from ..ai.prompts import mr_risk_scan_prompt, mr_summary_prompt
from ..config import settings
from ..gitlab.client import GitLabClient
from ..models import WebhookEnvelope
from ..rules.secret_detector import detect_secrets
from ..utils.text import smart_truncate


class MRHandler:
    def __init__(self, *, gitlab: GitLabClient | None = None, llm: LLMClient | None = None):
        self._gitlab = gitlab or GitLabClient()
        self._llm = llm or LLMClient()

    async def handle(self, envelope: WebhookEnvelope, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        project_id = envelope.project_id
        if not project_id:
            return {"skipped": True, "reason": "missing project_id"}

        object_attributes = envelope.object_attributes or payload.get("object_attributes") or {}
        action = str(object_attributes.get("action") or payload.get("event_action") or "").lower()
        if action not in {"open", "update", "reopen"}:
            return {"skipped": True, "reason": f"action_not_handled:{action}"}

        merge_request_iid = object_attributes.get("iid") or (envelope.merge_request or {}).get("iid")
        if not merge_request_iid:
            return {"skipped": True, "reason": "missing merge_request_iid"}

        merge_request_iid_int = int(merge_request_iid)

        try:
            mr = await self._gitlab.get_merge_request(project_id=project_id, merge_request_iid=merge_request_iid_int)
            changes = await self._gitlab.get_merge_request_changes(
                project_id=project_id, merge_request_iid=merge_request_iid_int
            )
        except Exception:
            return {"skipped": True, "reason": "failed_fetch_mr_or_changes"}

        changes_list = changes.get("changes") or []
        changed_files: list[str] = []
        diff_fragments: list[str] = []
        for c in changes_list:
            p = c.get("new_path") or c.get("old_path") or c.get("path")
            if p:
                changed_files.append(str(p))
            d = c.get("diff") or ""
            if d:
                diff_fragments.append(str(d))

        changed_files = sorted(set(changed_files))
        diff_text = "\n".join(diff_fragments)
        diff_text = smart_truncate(diff_text, max_chars=80_000)

        mr_title = str(mr.get("title") or object_attributes.get("title") or "")
        mr_desc = str(mr.get("description") or object_attributes.get("description") or "")

        llm_summary = await self._summarize_mr(title=mr_title, description=mr_desc, changed_files=changed_files)
        risk = await self._risk_scan(mr_summary=llm_summary.get("summary") if llm_summary else "", changed_files=changed_files, diff_text=diff_text)

        secret_hits = detect_secrets(text=diff_text).hits

        reviewers = await self._suggest_reviewers(
            project_id=project_id,
            mr=mr,
            changed_files=changed_files,
        )

        tests_warning = self._test_enforcement_hint(changed_files=changed_files)

        body = self._render_note(
            mr_title=mr_title,
            summary=llm_summary.get("summary") if llm_summary else "",
            key_changes=llm_summary.get("key_changes") if llm_summary else [],
            risk=risk,
            reviewers=reviewers,
            tests_warning=tests_warning,
            changed_files=changed_files[:30],
        )

        # Security / compliance section (heuristics + best-effort file existence checks).
        try:
            target_branch = str(mr.get("target_branch") or object_attributes.get("target_branch") or "")
            license_ok, license_name = await self._check_license_files(project_id=project_id, ref=target_branch)
            deps_ok = await self._check_dependency_manifests(project_id=project_id, ref=target_branch)

            security_lines: list[str] = []
            if secret_hits:
                security_lines.append("Potential secrets/API keys detected (heuristic):")
                for h in secret_hits[:10]:
                    security_lines.append(f"- {h}")
            else:
                security_lines.append("Potential secrets/API keys: none detected (heuristic).")

            security_lines.append("")
            security_lines.append(f"License file: {'found' if license_ok else 'missing'}" + (f" ({license_name})" if license_name else ""))
            security_lines.append(
                f"Dependency manifest: {'found' if deps_ok else 'missing'} (pyproject.toml or requirements.txt)."
            )

            body = f"{body}\n\nSecurity/Compliance checks:\n" + "\n".join(security_lines)

            # CI gating via Commit Status (optional, best-effort).
            ci_risk_level = "high" if secret_hits else (risk.get("risk_level") or "low")
            if ci_risk_level == "high":
                ci_state = "failed"
            elif ci_risk_level == "medium":
                ci_state = "failed" if settings.ci_block_on_medium else "pending"
            else:
                ci_state = "success"

            sha_target = (
                str(mr.get("sha") or "")
                or str((mr.get("last_commit") or {}).get("id") or "")
                or str((mr.get("last_commit") or {}).get("sha") or "")
            )
            if sha_target:
                await self._gitlab.create_commit_status(
                    project_id=project_id,
                    sha=sha_target,
                    state=ci_state,
                    context=f"{settings.ci_commit_status_context}/mr",
                    description=f"GitFlow Guardian MR security/compliance: {ci_risk_level}",
                    target_url=settings.ci_status_target_url or None,
                )
        except Exception:
            pass

        try:
            await self._gitlab.create_merge_request_note(
                project_id=project_id,
                merge_request_iid=merge_request_iid_int,
                body=body,
            )
        except Exception:
            # Never fail webhook.
            posted_note = False
        else:
            posted_note = True

        return {
            "mr_iid": merge_request_iid_int,
            "mr_title": mr_title,
            "summary": (llm_summary.get("summary") if llm_summary else ""),
            "key_changes": (llm_summary.get("key_changes") if llm_summary else []),
            "risk": risk,
            "reviewers": reviewers,
            "tests_warning": tests_warning,
            "posted_merge_request_note": posted_note,
        }

    async def _summarize_mr(self, *, title: str, description: str, changed_files: list[str]) -> dict[str, Any]:
        try:
            prompt = mr_summary_prompt(title=title, description=description, changed_files=changed_files)
            raw = await self._llm.chat_completion(messages=prompt, response_format="json_object")
            return self._llm.parse_json_strict(raw) or {}
        except Exception:
            # Fallback: heuristic summary.
            return {
                "summary": f"Updates: {', '.join(changed_files[:3])}" if changed_files else "Merge request changes",
                "key_changes": changed_files[:5],
            }

    async def _risk_scan(self, *, mr_summary: str, changed_files: list[str], diff_text: str) -> dict[str, Any]:
        # Heuristic baseline
        heuristic_risks: list[str] = []
        risky_markers = [
            (r"\beval\s*\(", "Use of `eval(...)`"),
            (r"\bexec\s*\(", "Use of `exec(...)`"),
            (r"\bsubprocess\.", "Subprocess usage"),
            (r"\bos\.system\s*\(", "Potential shell invocation"),
            (r"\bSELECT\s+\*\b", "SQL query uses `SELECT *`"),
            (r"\bpassword\b", "Potential handling of secrets/passwords"),
            (r"\bsecret\b", "Potential secret handling"),
            (r"\bchmod\b", "Filesystem permission changes"),
        ]
        for pattern, label in risky_markers:
            if re.search(pattern, diff_text, flags=re.IGNORECASE):
                heuristic_risks.append(label)

        # Heuristic by file types
        for p in changed_files:
            pl = p.lower()
            if pl.endswith((".yml", ".yaml", ".tf", ".json")) and ("k8s" in pl or "terraform" in pl):
                heuristic_risks.append("Infrastructure/config change")
            if "auth" in pl or "security" in pl:
                heuristic_risks.append("Authentication/security related changes")

        heuristic_risks = sorted(set(heuristic_risks))

        # LLM add-on (best effort)
        try:
            prompt = mr_risk_scan_prompt(mr_summary=mr_summary or "MR changes", changed_files=changed_files)
            raw = await self._llm.chat_completion(messages=prompt, response_format="json_object")
            data = self._llm.parse_json_strict(raw) or {}
            # Merge with heuristics, de-dup.
            risks = set(data.get("risks") or [])
            risks.update(heuristic_risks)
            data["risks"] = sorted(risks)
            # Keep risk_level if provided, else choose based on number of heuristics.
            if not data.get("risk_level"):
                data["risk_level"] = "high" if len(heuristic_risks) >= 3 else "medium" if heuristic_risks else "low"
            return data
        except Exception:
            return {
                "risk_level": "high" if len(heuristic_risks) >= 3 else "medium" if heuristic_risks else "low",
                "risks": heuristic_risks,
                "suggestions": [
                    "Review changed code carefully, especially around security and data access paths."
                ]
                if heuristic_risks
                else [],
            }

    async def _suggest_reviewers(
        self,
        *,
        project_id: int,
        mr: dict[str, Any],
        changed_files: list[str],
    ) -> list[str]:
        # 1) CODEOWNERS mapping if present.
        target_branch = str(mr.get("target_branch") or "")
        codeowners_text = ""
        if target_branch:
            try:
                codeowners_text = await self._gitlab.get_repository_file_raw(
                    project_id=project_id, file_path="CODEOWNERS", ref=target_branch
                )
            except Exception:
                codeowners_text = ""
        if codeowners_text.strip():
            owners = self._owners_for_codeowners(codeowners_text, changed_files=changed_files)
            if owners:
                return sorted(owners)[:8]

        # 2) Fallback: request from top project members (prototype: first N).
        try:
            members = await self._gitlab.get_project_members(project_id=project_id, all=False, per_page=20)
            usernames = [str(m.get("username") or "") for m in members if m.get("username")]
            usernames = [u for u in usernames if u]
            return [f"@{u}" for u in usernames[:6]]
        except Exception:
            return []

    def _owners_for_codeowners(self, codeowners_text: str, *, changed_files: list[str]) -> set[str]:
        rules: list[tuple[str, list[str]]] = []
        for raw_line in codeowners_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            pattern = parts[0]
            owners = parts[1:]
            rules.append((pattern, owners))

        matched: set[str] = set()
        for path in changed_files:
            for pattern, owners in rules:
                if self._codeowners_pattern_matches(pattern, path):
                    for o in owners:
                        if o.startswith("@"):
                            matched.add(o)
                        else:
                            matched.add(f"@{o}")
        return matched

    def _codeowners_pattern_matches(self, pattern: str, path: str) -> bool:
        # Minimal matcher for CODEOWNERS globs.
        pat = pattern.lstrip("/")
        p = path.lstrip("/")
        # Handle prefix patterns like `docs/*`
        if pat.endswith("/*"):
            return p.startswith(pat[:-2] + "/")
        # Convert wildcard to regex.
        pat_escaped = re.escape(pat).replace(r"\*", ".*")
        return re.fullmatch(pat_escaped, p) is not None

    def _test_enforcement_hint(self, *, changed_files: list[str]) -> str:
        if any("test" in f.lower() or f.lower().startswith("tests/") for f in changed_files):
            return "Tests appear to be touched in this MR. Ensure they cover the changed behavior."
        return (
            "No obvious test files were changed in this MR. Consider adding unit tests for the updated behavior "
            "(especially for edge cases and error paths)."
        )

    def _render_note(
        self,
        *,
        mr_title: str,
        summary: str,
        key_changes: list[str],
        risk: dict[str, Any],
        reviewers: list[str],
        tests_warning: str,
        changed_files: list[str],
    ) -> str:
        lines: list[str] = []
        lines.append("GitFlow Guardian: merge request review")
        lines.append("")
        if mr_title:
            lines.append(f"MR: {mr_title}")
            lines.append("")
        if summary:
            lines.append(summary)
            lines.append("")
        if key_changes:
            lines.append("Key changes:")
            for k in key_changes[:6]:
                lines.append(f"- {k}")
            lines.append("")
        risk_level = risk.get("risk_level") or "low"
        lines.append(f"Risk level: {risk_level}")
        risks = risk.get("risks") or []
        if risks:
            lines.append("Potential risks:")
            for r in risks[:6]:
                lines.append(f"- {r}")
            lines.append("")
        suggestions = risk.get("suggestions") or []
        if suggestions:
            lines.append("Suggestions:")
            for s in suggestions[:5]:
                lines.append(f"- {s}")
            lines.append("")
        if reviewers:
            lines.append("Suggested reviewers:")
            for r in reviewers:
                lines.append(f"- {r}")
            lines.append("")
        lines.append(f"Testing guidance: {tests_warning}")
        if changed_files:
            lines.append("")
            lines.append("Changed files (sample):")
            for f in changed_files[:12]:
                lines.append(f"- {f}")
        return "\n".join(lines)

    async def _check_license_files(self, *, project_id: int, ref: str) -> tuple[bool, str]:
        """
        Best-effort: check presence of LICENSE/COPYING files on `ref`.
        """
        effective_ref = ref
        if not effective_ref:
            try:
                effective_ref = await self._gitlab.get_project_default_branch(project_id=project_id)
            except Exception:
                effective_ref = ""

        if not effective_ref:
            return False, ""

        for p in ["LICENSE", "COPYING"]:
            try:
                txt = await self._gitlab.get_repository_file_raw(project_id=project_id, file_path=p, ref=effective_ref)
                if txt and txt.strip():
                    return True, p
            except Exception:
                continue

        return False, ""

    async def _check_dependency_manifests(self, *, project_id: int, ref: str) -> bool:
        """
        Best-effort: check pyproject.toml or requirements.txt existence on `ref`.
        """
        effective_ref = ref
        if not effective_ref:
            try:
                effective_ref = await self._gitlab.get_project_default_branch(project_id=project_id)
            except Exception:
                effective_ref = ""

        if not effective_ref:
            return False

        for p in ["pyproject.toml", "requirements.txt"]:
            try:
                txt = await self._gitlab.get_repository_file_raw(project_id=project_id, file_path=p, ref=effective_ref)
                if txt is not None:
                    return True
            except Exception:
                continue

        return False

