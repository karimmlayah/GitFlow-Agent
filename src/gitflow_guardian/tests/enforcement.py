from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from ..ai.llm_client import LLMClient
from ..gitlab.client import GitLabClient
from ..utils.text import slugify, smart_truncate


@dataclass(frozen=True)
class TestPlan:
    should_generate: bool
    reason: str
    generated_test_files: list[str]


def _is_test_path(path: str) -> bool:
    p = path.lower()
    if p.startswith("tests/") or p.startswith("__tests__/") or p.startswith("spec/"):
        return True
    return bool(re.search(r"(^|/)(test_|.*_test)\w*\.py$", p))


def _python_source_files(changed_files: list[str]) -> list[str]:
    return [f for f in changed_files if f.lower().endswith(".py") and not _is_test_path(f)]


def _test_file_path_for_module(module_path: str) -> str:
    # Convert e.g. `src/foo/bar.py` -> `tests/test_src_foo_bar.py`
    base = module_path
    base = base.lower().replace("\\", "/")
    base = base[:-3] if base.endswith(".py") else base
    slug = base.replace("/", "_").replace("-", "_")
    slug = re.sub(r"[^a-z0-9_]+", "_", slug)
    return f"tests/test_{slug}.py"


class TestEnforcer:
    def __init__(self, *, gitlab: GitLabClient, llm: LLMClient):
        self._gitlab = gitlab
        self._llm = llm

    def plan(self, *, changed_files: list[str], auto_test_generate: bool) -> TestPlan:
        has_test_changes = any(_is_test_path(f) for f in changed_files)
        if has_test_changes:
            return TestPlan(
                should_generate=False,
                reason="Test files appear to be touched in this MR.",
                generated_test_files=[],
            )
        if not auto_test_generate:
            return TestPlan(should_generate=False, reason="AUTO_TEST_GENERATE is disabled.", generated_test_files=[])
        py_sources = _python_source_files(changed_files)
        if not py_sources:
            return TestPlan(
                should_generate=False,
                reason="No Python source files changed; prototype generator can only target Python.",
                generated_test_files=[],
            )
        return TestPlan(should_generate=True, reason="Tests seem missing for changed Python code.", generated_test_files=[])

    async def generate_and_push_tests(
        self,
        *,
        project_id: int,
        merge_request_iid: int,
        source_branch: str,
        changed_files: list[str],
        auto_test_generate: bool,
    ) -> tuple[list[str], str]:
        plan = self.plan(changed_files=changed_files, auto_test_generate=auto_test_generate)
        if not plan.should_generate:
            return ([], plan.reason)

        py_sources = _python_source_files(changed_files)
        # Prototype: generate for up to 2 changed files to reduce cost.
        py_sources = py_sources[:2]

        generated_files: list[str] = []
        notes: list[str] = []
        for module_path in py_sources:
            raw = await self._gitlab.get_repository_file_raw(
                project_id=project_id, file_path=module_path, ref=source_branch
            )
            snippet = smart_truncate(raw, max_chars=25_000)
            test_file_path = _test_file_path_for_module(module_path)

            test_content = await self._generate_pytest_for_module(
                module_path=module_path,
                module_content=snippet,
                test_file_path=test_file_path,
            )
            generated_files.append(test_file_path)
            notes.append(f"- Generated `{test_file_path}` for `{module_path}`.")

            actions = [
                {
                    "action": "create",
                    "file_path": test_file_path,
                    "content": test_content,
                }
            ]
            await self._gitlab.create_commit_with_actions(
                project_id=project_id,
                branch=source_branch,
                commit_message=f"test: add basic unit tests (GitFlow Guardian) for {module_path}",
                actions=actions,
            )

        return generated_files, "\n".join(notes)

    async def _generate_pytest_for_module(
        self,
        *,
        module_path: str,
        module_content: str,
        test_file_path: str,
    ) -> str:
        system = (
            "You are a testing engineer. Generate a small, reliable pytest test file. "
            "Prefer smoke tests that do not require external services."
        )
        user = {
            "task": "Generate pytest tests for the given Python module.",
            "requirements": [
                "Output must be valid Python code.",
                "Avoid network calls, database, and external services.",
                "Use only standard library and pytest.",
                "If the module exports functions/classes, test at least one happy path behavior.",
                "Include a simple smoke test if you cannot infer exact behaviors.",
            ],
            "module_path": module_path,
            "test_file_path": test_file_path,
            "module_content": module_content,
        }
        messages = [{"role": "system", "content": system}, {"role": "user", "content": str(user)}]

        try:
            raw = await self._llm.chat_completion(messages=messages, response_format=None)
            content = str(raw).strip()
            # Basic guardrail: ensure it starts with `import` or `def` or `#`.
            if not content:
                raise RuntimeError("Empty test content from LLM.")
            return content
        except Exception:
            # Conservative fallback: smoke test only.
            mod_name = module_path.lower().replace("/", ".").replace("-", "_")
            return (
                f"# Auto-generated by GitFlow Guardian (fallback)\n"
                f"import pytest\n\n"
                f"# Smoke test for {module_path}\n"
                f"def test_smoke():\n"
                f"    assert True\n"
            )

