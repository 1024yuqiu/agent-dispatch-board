"""Smaller findings of the second review: one version source, ASCII-only header numbers,
validators scoped to what they describe, MCP acceptance and artifacts, tokens from stdin."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from importlib.metadata import version

import anyio
import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError

import dispatchboard
from dispatchboard import cli
from dispatchboard.api import create_app
from dispatchboard.api.app import parse_cursor, parse_if_match
from dispatchboard.auth import TokenRegistry, demo_token
from dispatchboard.client import DispatchClient
from dispatchboard.config import Settings
from dispatchboard.errors import ValidationFailed
from dispatchboard.mcp_server import build_server

from .test_mcp import _payload

SHA = "d" * 64


def auth(agent: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {demo_token(agent)}"}


@pytest.fixture
def http(db_path: str) -> Iterator[TestClient]:
    app = create_app(Settings(db_path=db_path, tokens=TokenRegistry.demo()), start_background=False)
    with TestClient(app) as client:
        yield client


def test_one_version_source(http: TestClient) -> None:
    assert dispatchboard.__version__ == version("agent-dispatch-board")
    assert http.get("/openapi.json").json()["info"]["version"] == dispatchboard.__version__


@pytest.mark.parametrize("text", ["²", "١٢", "12x", "", "9" * 20, "-1"])
def test_header_numbers_are_ascii_decimal(text: str) -> None:
    assert parse_cursor(text) is None
    with pytest.raises(ValidationFailed):
        parse_if_match(f'"{text}"')
    assert parse_cursor(" 12 ") == 12
    assert parse_if_match('W/"3"') == 3


def test_a_non_ascii_digit_in_if_match_is_a_clean_422(http: TestClient) -> None:
    task = http.post("/api/tasks", json={"title": "t"}, headers=auth("planner")).json()
    res = http.post(
        f"/api/tasks/{task['id']}/revisions",
        json={"title": "t", "body": "new"},
        headers={**auth("planner"), "If-Match": '"²"'.encode("latin-1")},  # type: ignore[dict-item]
    )
    assert res.status_code == 422
    assert res.json()["field"] == "If-Match"


def test_the_detail_etag_describes_the_detail_and_the_brief_has_its_own(http: TestClient) -> None:
    task = http.post("/api/tasks", json={"title": "t", "body": "b"}, headers=auth("planner")).json()
    first = http.get(f"/api/tasks/{task['id']}", headers=auth("owl"))
    assert first.headers["ETag"].startswith('W/"')
    assert first.headers["Brief-Revision"] == "1"
    claimed = http.post(f"/api/tasks/{task['id']}/claim", headers=auth("owl")).json()
    http.post(
        f"/api/tasks/{task['id']}/report",
        json={"type": "progress", "generation": claimed["generation"], "percent": 10},
        headers=auth("owl"),
    )
    second = http.get(f"/api/tasks/{task['id']}", headers=auth("owl"))
    assert second.headers["Brief-Revision"] == "1"  # same brief ...
    assert second.headers["ETag"] != first.headers["ETag"]  # ... but a different representation
    brief = http.get(f"/api/tasks/{task['id']}/brief", headers=auth("owl"))
    assert brief.headers["ETag"] == '"1"'
    assert (brief.json()["revision"], brief.json()["body"]) == (1, "b")
    revised = http.post(
        f"/api/tasks/{task['id']}/revisions",
        json={"title": "t", "body": "b2"},
        headers={**auth("planner"), "If-Match": brief.headers["ETag"]},
    )
    assert revised.status_code == 201
    stale = http.post(
        f"/api/tasks/{task['id']}/revisions",
        json={"title": "t", "body": "b3"},
        headers={**auth("planner"), "If-Match": brief.headers["ETag"]},
    )
    assert stale.status_code == 409


def test_mcp_shows_the_acceptance_requirement_and_records_fenced_artifacts(
    http: TestClient,
) -> None:
    manager = DispatchClient("", demo_token("planner"), http=http)
    task_id = manager.create_task("Ship", "b", acceptance="trusted:unit")["id"]
    server = build_server(DispatchClient("", demo_token("kestrel"), http=http))

    async def scenario() -> None:
        rows = _payload(await server.call_tool("list_tasks", {}))
        row = rows[0] if isinstance(rows, list) else rows
        assert (row["acceptance"], row["acceptance_state"]) == ("trusted:unit", "not_done")
        claimed = _payload(await server.call_tool("claim_task", {"task_id": task_id}))
        gen = claimed["generation"]
        with pytest.raises(ToolError, match="fence-rejected"):
            await server.call_tool(
                "submit_artifact",
                {"task_id": task_id, "generation": gen + 5, "name": "r", "uri": "artifact://r"},
            )
        await server.call_tool(
            "submit_artifact",
            {
                "task_id": task_id,
                "generation": gen,
                "name": "result",
                "uri": "artifact://result",
                "sha256": SHA,
            },
        )

    anyio.run(scenario)
    events = [e for e in manager.iter_events(task_id) if e["type"] == "artifact"]
    assert [(e["actor"], e["data"]["sha256"], e["data"]["revision"]) for e in events] == [
        ("kestrel", SHA, 1)
    ]


def test_api_commands_read_the_token_from_stdin(
    http: TestClient, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cli, "_client", lambda args: DispatchClient("", cli._api_token(args), http=http)
    )
    monkeypatch.delenv("DISPATCH_TOKEN", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(demo_token("owl") + "\n"))
    assert cli.main(["whoami", "--token-stdin", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agent"] == "owl"
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(["whoami", "--token-stdin"]) == cli.EXIT_USAGE
    monkeypatch.setenv("DISPATCH_TOKEN", demo_token("magpie"))
    assert cli.main(["whoami", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agent"] == "magpie"
