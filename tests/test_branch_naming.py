from __future__ import annotations

from gitflow_guardian.rules.branch_naming import is_allowed_prefix, suggest_branch_name


def test_is_allowed_prefix():
    assert is_allowed_prefix("feature/add-login")
    assert is_allowed_prefix("bugfix/fix-typo")
    assert is_allowed_prefix("hotfix/urgent-outage")
    assert not is_allowed_prefix("dev")


def test_suggest_branch_name_defaults_to_feature():
    suggested = suggest_branch_name(current_branch="dev", commit_messages=["implement new feature"])
    assert suggested.startswith("feature/")


def test_suggest_branch_name_bugfix():
    suggested = suggest_branch_name(current_branch="dev", commit_messages=["fix broken flow", "bug in auth"])
    assert suggested.startswith("bugfix/")

