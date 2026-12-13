"""Runs the node tests of the web UI's pure helpers (bounded diff, throttle, stream cursor,
SSE parsing, token handling). Skipped when node is not installed."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_web_ui_helpers() -> None:
    result = subprocess.run(
        ["node", str(ROOT / "tests" / "js" / "app.test.js")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 failed" in result.stdout
