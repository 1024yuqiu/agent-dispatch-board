"""REST API tests through FastAPI's TestClient."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from dispatchboard.api import create_app
from dispatchboard.api.observability import JsonFormatter, request_id_var
from dispatchboard.auth import TokenEntry, TokenRegistry, hash_token
from dispatchboard.clock import FakeClock
from dispatchboard.config import Settings
from dispatchboard.models import Role
from dispatchboard.storage.sqlite import load_migrations

TOKENS = {
    "planner": ("manager", "tok-manager"),
    "worker-a": ("worker", "tok-a"),
    "worker-b": ("worker", "tok-b"),
}


def auth(agent: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[agent][1]}"}


def make_settings(db_path: str, **overrides: object) -> Settings:
    registry = TokenRegistry(
        TokenEntry(agent, Role(role), hash_token(token)) for agent, (role, token) in TOKENS.items()
    )
    settings = Settings(db_path=db_path, tokens=registry, sse_poll_interval=0.01)
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


@pytest.fixture
def api_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def client(db_path: str, api_clock: FakeClock) -> Iterator[TestClient]:
    app = create_app(make_settings(db_path), clock=api_clock, start_background=False)
    with TestClient(app) as c:
        yield c


def create(client: TestClient, title: str = "Write the docs", **extra: object) -> dict[str, object]:
    res = client.post(
        "/api/tasks", json={"title": title, "body": "body", **extra}, headers=auth("planner")
    )
    assert res.status_code == 201, res.text
    return dict(res.json())


def test_health_ready_and_request_ids(client: TestClient) -> None:
    res = client.get("/healthz")
    assert res.json() == {"status": "ok"}
    assert len(res.headers["x-request-id"]) == 32
    res = client.get("/readyz", headers={"X-Request-ID": "trace-123"})
    assert res.json() == {"status": "ready", "schema_version": len(load_migrations())}
    assert res.headers["x-request-id"] == "trace-123"
    res = client.get("/healthz", headers={"X-Request-ID": "bad id with spaces"})
    assert res.headers["x-request-id"] != "bad id with spaces"


def test_auth_is_required(client: TestClient) -> None:
    res = client.get("/api/tasks")
    assert res.status_code == 401
    assert res.headers["content-type"].startswith("application/problem+json")
    assert res.headers["www-authenticate"] == "Bearer"
    body = res.json()
    assert body["type"] == "/problems/unauthorized"
    assert body["request_id"] == res.headers["x-request-id"]
    res = client.get("/api/tasks", headers={"Authorization": "Bearer nope"})
    assert res.status_code == 401
    assert client.get("/api/tasks", headers={"Authorization": "Basic abc"}).status_code == 401
    assert client.get("/api/whoami", headers=auth("worker-a")).json() == {
        "agent": "worker-a",
        "role": "worker",
    }


def test_public_read(db_path: str) -> None:
    app = create_app(make_settings(db_path, public_read=True), start_background=False)
    with TestClient(app) as c:
        assert c.get("/api/tasks").status_code == 200
        assert c.post("/api/tasks", json={"title": "x"}).status_code == 401
        assert c.get("/api/config").json()["public_read"] is True


def test_roles_are_enforced(client: TestClient) -> None:
    res = client.post("/api/tasks", json={"title": "x"}, headers=auth("worker-a"))
    assert res.status_code == 403
    assert res.json()["type"] == "/problems/forbidden"
    task = create(client)
    res = client.post(
        f"/api/tasks/{task['id']}/force", json={"reason": "mine"}, headers=auth("worker-a")
    )
    assert res.status_code == 403


def test_validation_errors_are_problems(client: TestClient) -> None:
    res = client.post("/api/tasks", json={"title": ""}, headers=auth("planner"))
    assert res.status_code == 422
    body = res.json()
    assert body["type"] == "/problems/validation-failed"
    assert body["errors"][0]["loc"][-1] == "title"
    res = client.post("/api/tasks", json={"title": "a\nb"}, headers=auth("planner"))
    assert res.status_code == 422
    res = client.post("/api/tasks/1/report", json={"type": "bogus"}, headers=auth("worker-a"))
    assert res.status_code == 422
    assert client.get("/nope").status_code == 404


def test_task_lifecycle(client: TestClient, api_clock: FakeClock) -> None:
    created = client.post(
        "/api/tasks",
        json={"title": "Ship it", "body": "now", "priority": 2, "labels": ["release"]},
        headers=auth("planner"),
    )
    assert created.status_code == 201
    task_id = created.json()["id"]
    assert created.headers["location"] == f"/api/tasks/{task_id}"

    claimed = client.post(
        f"/api/tasks/{task_id}/claim", json={"ttl_seconds": 30}, headers=auth("worker-a")
    ).json()
    assert claimed["status"] == "running"
    assert claimed["generation"] == 1
    assert claimed["lease"]["owner"] == "worker-a"
    assert claimed["lease"]["live"] is True
    assert claimed["lease"]["seconds_left"] == 30

    conflict = client.post(f"/api/tasks/{task_id}/claim", headers=auth("worker-b"))
    assert conflict.status_code == 409
    assert conflict.json()["type"] == "/problems/claim-rejected"
    assert conflict.json()["reason"] == "held_by_other"
    assert conflict.json()["holder"] == "worker-a"

    gen = claimed["generation"]
    ok = client.post(
        f"/api/tasks/{task_id}/report",
        json={"type": "progress", "generation": gen, "percent": 50},
        headers=auth("worker-a"),
    )
    assert ok.json()["progress"] == 50
    renewed = client.post(
        f"/api/tasks/{task_id}/renew",
        json={"generation": gen, "ttl_seconds": 60},
        headers=auth("worker-a"),
    )
    assert renewed.json()["lease"]["seconds_left"] == 60
    for payload in (
        {"type": "note", "generation": gen, "text": "looking good"},
        {"type": "artifact", "generation": gen, "name": "log", "uri": "artifact://log"},
    ):
        res = client.post(f"/api/tasks/{task_id}/report", json=payload, headers=auth("worker-a"))
        assert res.status_code == 200, res.text

    # simulate a pause past the lease, a takeover and a stale write
    api_clock.advance(61)
    taken = client.post(f"/api/tasks/{task_id}/claim", headers=auth("worker-b")).json()
    assert taken["generation"] == 2
    stale = client.post(
        f"/api/tasks/{task_id}/report",
        json={"type": "status", "generation": gen, "status": "done", "revision": 1},
        headers=auth("worker-a"),
    )
    assert stale.status_code == 409
    problem = stale.json()
    assert problem["type"] == "/problems/fence-rejected"
    assert problem["reason"] == "stale_generation"
    assert problem["current_generation"] == 2

    done = client.post(
        f"/api/tasks/{task_id}/report",
        json={
            "type": "status",
            "generation": 2,
            "status": "done",
            "message": "shipped",
            "revision": 1,
        },
        headers=auth("worker-b"),
    ).json()
    assert done["status"] == "done"
    assert done["lease"] is None

    detail = client.get(f"/api/tasks/{task_id}", headers=auth("worker-a")).json()
    kinds = [e["type"] for e in detail["events"]]
    assert kinds.count("fence_rejected") == 1
    assert kinds.count("lease_expired") == 1
    assert kinds[-2:] == ["status", "released"]
    assert detail["revisions"][0]["revision"] == 1
    assert "server_time" in detail

    revised = client.post(
        f"/api/tasks/{task_id}/revisions",
        json={
            "title": "Ship it",
            "body": "now, with notes",
            "reopen": True,
            "expected_revision": 1,
            "expected_completion": detail["completion_event_id"],
        },
        headers=auth("planner"),
    )
    assert revised.status_code == 201
    assert revised.json()["status"] == "queued"
    assert revised.json()["revision"] == 2
    revs = client.get(f"/api/tasks/{task_id}/revisions", headers=auth("planner")).json()["items"]
    assert [r["revision"] for r in revs] == [1, 2]
    events = client.get(f"/api/tasks/{task_id}/events", headers=auth("planner")).json()["items"]
    assert events[-1]["data"]["cause"] == "reopen"


def test_release_force_and_list(client: TestClient) -> None:
    a = create(client, "alpha", labels=["sim"])
    b = create(client, "beta", priority=5)
    claimed = client.post(f"/api/tasks/{a['id']}/claim", headers=auth("worker-a")).json()
    released = client.post(
        f"/api/tasks/{a['id']}/release",
        json={"generation": claimed["generation"], "reason": "later"},
        headers=auth("worker-a"),
    )
    assert released.json()["status"] == "queued"
    forced = client.post(
        f"/api/tasks/{b['id']}/force",
        json={"agent": "worker-b", "reason": "assigning", "ttl_seconds": 120},
        headers=auth("planner"),
    ).json()
    assert forced["lease"]["owner"] == "worker-b"

    def ids(query: str) -> list[int]:
        res = client.get(f"/api/tasks?{query}", headers=auth("worker-a"))
        assert res.status_code == 200, res.text
        return [t["id"] for t in res.json()["items"]]

    assert ids("status=queued") == [a["id"]]
    assert ids("status=queued&status=running&order=id") == [a["id"], b["id"]]
    assert ids("order=queue") == [b["id"], a["id"]]
    assert ids("owner=worker-b") == [b["id"]]
    assert ids("label=sim") == [a["id"]]
    assert ids("exclude_label=sim") == [b["id"]]
    assert ids("q=alp") == [a["id"]]
    assert ids("limit=1&offset=1&order=id") == [b["id"]]
    assert client.get("/api/tasks?order=sideways", headers=auth("planner")).status_code == 422
    missing = client.get("/api/tasks/999", headers=auth("planner"))
    assert missing.status_code == 404
    assert missing.json()["type"] == "/problems/not-found"

    summary = client.get("/api/summary", headers=auth("planner")).json()
    assert summary["counts"]["queued"] == 1
    assert summary["counts"]["running"] == 1
    metrics = client.get("/api/metrics", headers=auth("planner")).json()
    assert {a["agent"] for a in metrics["agents"]} == {"worker-a", "worker-b"}
    assert client.get("/api/metrics", headers=auth("planner")).json() == metrics  # cached


def test_sse_stream(client: TestClient) -> None:
    create(client, "one")
    create(client, "two")
    with client.stream("GET", "/events/stream?after=0&max_events=2", headers=auth("worker-a")) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        text = "".join(r.iter_text())
    blocks = [b for b in text.split("\n\n") if b.startswith("id:")]
    assert len(blocks) == 2
    first = dict(line.split(": ", 1) for line in blocks[0].splitlines())
    assert first["id"] == "1"
    assert first["event"] == "created"
    assert json.loads(first["data"])["task_id"] == 1
    # resume with Last-Event-ID; credentials only travel in the Authorization header
    with client.stream(
        "GET", "/events/stream?max_events=1", headers={"Last-Event-ID": "1", **auth("worker-b")}
    ) as r:
        text = "".join(r.iter_text())
    assert "id: 2" in text
    assert client.get("/events/stream?max_events=1").status_code == 401
    assert client.get("/events/stream?max_events=1&access_token=tok-b").status_code == 401


def test_openapi_and_ui(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    for path in (
        "/api/tasks",
        "/api/tasks/{task_id}/claim",
        "/api/tasks/{task_id}/report",
        "/api/tasks/{task_id}/force",
        "/api/metrics",
        "/events/stream",
    ):
        assert path in spec["paths"]
    assert client.get("/docs").status_code == 200
    index = client.get("/")
    assert index.status_code == 200
    assert "app.js" in index.text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200


def test_background_reaper_requeues(db_path: str) -> None:
    clock = FakeClock()
    app = create_app(make_settings(db_path, reaper_interval=0.02), clock=clock)
    with TestClient(app) as c:
        task = create(c)
        c.post(f"/api/tasks/{task['id']}/claim", json={"ttl_seconds": 5}, headers=auth("worker-a"))
        clock.advance(6)
        deadline = time.time() + 5
        status = "running"
        while time.time() < deadline and status != "queued":
            time.sleep(0.05)
            status = c.get(f"/api/tasks/{task['id']}", headers=auth("worker-a")).json()["status"]
        assert status == "queued"


def test_json_log_format() -> None:
    record = logging.LogRecord(
        "dispatchboard.test", logging.INFO, __file__, 1, "hello %s", ("world",), None
    )
    record.path = "/api/tasks"
    token = request_id_var.set("req-1")
    try:
        line = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)
    assert line["msg"] == "hello world"
    assert line["level"] == "info"
    assert line["request_id"] == "req-1"
    assert line["path"] == "/api/tasks"
