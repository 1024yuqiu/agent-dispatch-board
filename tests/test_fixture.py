"""The agent fixture's acceptance checks discriminate: each one fails on the starting code."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "agent-fixture"
TASKS = json.loads((FIXTURE / "tasks.json").read_text(encoding="utf-8"))["tasks"]


@pytest.mark.parametrize("task", TASKS, ids=[t["title"] for t in TASKS])
def test_each_check_fails_before_the_task_is_done(task: dict[str, str]) -> None:
    command = task["check"].split()
    assert command[:3] == ["python", "-m", "unittest"]
    result = subprocess.run(
        [sys.executable, *command[1:]],
        cwd=FIXTURE,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0, result.stderr
    assert "Ran " in result.stderr  # the check ran (and failed), it did not crash on import
