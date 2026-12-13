"""Idempotent replays say exactly what they know (R11): a legacy key has no original outcome,
a replayed body shows its lease as it was then, and keyed CLI edits never read the task."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dispatchboard import cli
from dispatchboard.api import create_app
from dispatchboard.auth import TokenRegistry, demo_token
from dispatchboard.clock import FakeClock, to_iso
from dispatchboard.config import Settings
from dispatchboard.service import _request_digest
from dispatchboard.storage.sqlite import SqliteRepository


def auth(agent: str, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {demo_token(agent)}"}
    if key:
        headers["Idempotency-Key"] = key
    return headers


@pytest.fixture
def board(tmp_path: Path) -> Iterator[tuple[TestClient, FakeClock, str]]:
    clock = FakeClock()
    path = str(tmp_path / "board.db")
    app = create_app(
        Settings(db_path=path, tokens=TokenRegistry.demo()), clock=clock, start_background=False
    )
    with TestClient(app) as client:
        yield client, clock, path


def test_a_key_recorded_before_outcomes_were_stored_has_no_original_outcome(
    board: tuple[TestClient, FakeClock, str],
) -> None:
    client, clock, path = board
    first = client.post("/api/tasks", json={"title": "made long ago"}, headers=auth("planner"))
    task_id = first.json()["id"]
    # a key of the previous schema: request digest and task, but no stored outcome
    digest = _request_digest(
        {"title": "old", "body": "", "priority": 0, "labels": [], "acceptance": None}
    )
    repo = SqliteRepository(path)
    conn = repo.raw_connection()
    conn.execute(
        "INSERT INTO idempotency_keys (actor, key, operation, request_sha256, task_id,"
        " generation, created_at, outcome) VALUES (?, ?, 'create', ?, ?, 0, ?, NULL)",
        ("planner", "legacy-key", digest, task_id, to_iso(clock.now())),
    )
    repo.close()
    res = client.post("/api/tasks", json={"title": "old"}, headers=auth("planner", "legacy-key"))
    assert res.status_code == 200
    assert res.headers["idempotent-replayed"] == "true"
    body = res.json()
    assert set(body) == {"replay"}  # no task fields presented as the original outcome
    assert body["replay"]["original_outcome_available"] is False
    assert body["replay"]["current"]["id"] == task_id


def test_a_replayed_body_shows_the_lease_as_it_was_recorded(
    board: tuple[TestClient, FakeClock, str],
) -> None:
    client, clock, _ = board
    task_id = client.post("/api/tasks", json={"title": "t"}, headers=auth("planner")).json()["id"]
    body = {"reason": "take it", "agent": "kestrel", "ttl_seconds": 60}
    first = client.post(f"/api/tasks/{task_id}/force", json=body, headers=auth("planner", "k1"))
    assert first.json()["lease"]["live"] is True
    clock.advance(600)  # the lease is long gone
    again = client.post(f"/api/tasks/{task_id}/force", json=body, headers=auth("planner", "k1"))
    replay = again.json()
    assert replay["replay"]["original_outcome_available"] is True
    # the body is the outcome as recorded: its lease fields are as of recorded_at ...
    assert replay["lease"]["live"] is True
    assert replay["lease"]["seconds_left"] == pytest.approx(60)
    assert replay["replay"]["recorded_at"] == first.json()["updated_at"]
    # ... and only replay.current says what holds now
    assert replay["replay"]["current"]["lease"]["live"] is False
    third = client.post(f"/api/tasks/{task_id}/force", json=body, headers=auth("planner", "k1"))
    assert third.json()["lease"] == replay["lease"]  # stable across retries


def test_a_keyed_cli_revision_needs_explicit_inputs(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(
        ["revise", "1", "--idempotency-key", "k", "--body", "v2", "--url", "http://127.0.0.1:9"]
    )
    assert code == cli.EXIT_USAGE
    assert "--expected-revision" in capsys.readouterr().err


def test_a_keyed_cli_retry_sends_the_same_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reviewer's case: the first response is lost, the retry must not read the (changed)
    task to rebuild its request."""
    sent: list[dict[str, Any]] = []

    class Fake:
        def __enter__(self) -> Fake:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def get_task(self, *a: Any, **k: Any) -> dict[str, Any]:
            raise AssertionError("a keyed revision must not read the task")

        def revise_task(self, *a: Any, **k: Any) -> dict[str, Any]:
            sent.append({"args": a, **k})
            return {"replay": {"recorded_at": "x", "current": _task()}, **_task()}

    monkeypatch.setattr(cli, "_client", lambda args: Fake())
    argv = [
        "revise", "1", "--idempotency-key", "k", "--expected-revision", "1",
        "--title", "t", "--body", "v2", "--reopen", "--completion", "4",
    ]  # fmt: skip
    assert cli.main(argv) == 0
    assert cli.main(argv) == 0
    assert sent[0] == sent[1]


def _task() -> dict[str, Any]:
    return {
        "id": 1,
        "status": "queued",
        "priority": 0,
        "generation": 1,
        "revision": 2,
        "title": "t",
        "lease": None,
    }


def test_human_output_says_replayed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Fake:
        def __enter__(self) -> Fake:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def create_task(self, *a: Any, **k: Any) -> dict[str, Any]:
            return {
                "replay": {"recorded_at": "2025-01-06T09:00:00Z", "current": _task()},
                **_task(),
            }

    monkeypatch.setattr(cli, "_client", lambda args: Fake())
    assert cli.main(["create", "--title", "t", "--idempotency-key", "k"]) == 0
    out = capsys.readouterr().out
    assert "replayed" in out
    assert "the task now" in out
