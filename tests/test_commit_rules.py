from __future__ import annotations

from gitflow_guardian.rules.commit_rules import heuristic_check_commit_message


def test_heuristic_commit_message_empty():
    finding = heuristic_check_commit_message("")
    assert finding.is_meaningful is False
    assert "Empty commit message" in finding.issues


def test_heuristic_commit_message_placeholder_warns():
    finding = heuristic_check_commit_message("update")
    assert finding.is_meaningful is False
    assert any("placeholder" in issue.lower() or "vague" in issue.lower() for issue in finding.issues)

