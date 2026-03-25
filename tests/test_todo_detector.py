from __future__ import annotations

from gitflow_guardian.rules.todo_detector import detect_todo_debug


def test_todo_detector_finds_todo_and_fixme():
    diff = "+ // TODO: fix this\n- // FIXME: handle edge\n"
    hits = detect_todo_debug(diff)
    assert "TODO" in hits
    assert "FIXME" in hits

