"""SDK types track the API models (D5); terminal control characters are escaped."""

from __future__ import annotations

import typing

import pytest
from pydantic import BaseModel

from dispatchboard import types as sdk_types
from dispatchboard.api import schemas
from dispatchboard.cli import _task_line
from dispatchboard.textsafe import safe_text

PAIRS: list[tuple[type[BaseModel], type]] = [
    (schemas.LeaseOut, sdk_types.LeaseDict),
    (schemas.TaskOut, sdk_types.TaskDict),
    (schemas.TaskDetailOut, sdk_types.TaskDetailDict),
    (schemas.RevisionOut, sdk_types.RevisionDict),
    (schemas.EventOut, sdk_types.EventDict),
    (schemas.TaskListOut, sdk_types.TaskPageDict),
    (schemas.EventPageOut, sdk_types.EventPageDict),
    (schemas.RevisionPageOut, sdk_types.RevisionPageDict),
    (schemas.SummaryOut, sdk_types.SummaryDict),
    (schemas.BoardOut, sdk_types.BoardDict),
    (schemas.BoardColumnOut, sdk_types.BoardColumnDict),
    (schemas.WhoAmIOut, sdk_types.WhoAmIDict),
    (schemas.ConfigOut, sdk_types.ConfigDict),
]


@pytest.mark.parametrize(("model", "typed"), PAIRS, ids=[m.__name__ for m, _ in PAIRS])
def test_sdk_typed_dicts_match_the_api_models(model: type[BaseModel], typed: type) -> None:
    assert set(typing.get_type_hints(typed)) == set(model.model_fields)


def test_terminal_control_characters_are_escaped() -> None:
    evil = "fix\x1b[2J\x1b[31mthe build\r\u202edone\x07"
    shown = safe_text(evil)
    assert "\x1b" not in shown
    assert "\r" not in shown
    assert "\u202e" not in shown
    assert "\\x1b[2J" in shown
    assert "\\u202e" in shown
    assert safe_text("a\nb\tc", multiline=True) == "a\nb\tc"
    assert safe_text("a\nb") == "a\\x0ab"
    line = _task_line(
        {
            "id": 1,
            "status": "queued",
            "priority": 0,
            "generation": 0,
            "revision": 1,
            "lease": None,
            "title": evil,
        }
    )
    assert "\x1b" not in line
