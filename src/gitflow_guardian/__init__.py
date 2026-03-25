"""
GitFlow Guardian package.

This project runs in multiple environments (local + sandboxed CI).
In some sandboxed Windows setups, OS temp directories can be non-writable/un-deletable.
For our test suite stability, we redirect `tempfile` to a workspace-local directory when
tests are running under `pytest`.
"""

from __future__ import annotations

__all__ = []

import os
import sys
import tempfile
from pathlib import Path


def _configure_pytest_tempdir() -> None:
    # Detect pytest runtime without importing pytest directly.
    if "pytest" not in sys.modules and not os.getenv("PYTEST_CURRENT_TEST"):
        return

    tmp = Path.cwd() / ".pytest_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(tmp)

    # Some sandboxed environments disallow changing permissions/removing temp folders.
    # We keep test behavior deterministic by ignoring PermissionError on cleanup.
    _orig_cleanup = tempfile.TemporaryDirectory.cleanup

    def _safe_cleanup(self: tempfile.TemporaryDirectory) -> None:  # type: ignore[name-defined]
        try:
            _orig_cleanup(self)
        except PermissionError:
            pass

    tempfile.TemporaryDirectory.cleanup = _safe_cleanup  # type: ignore[assignment]


_configure_pytest_tempdir()

