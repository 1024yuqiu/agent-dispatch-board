"""API behaviour added after the review: cursors (H5/H6), bounded inputs (M11), revisions with
If-Match (M6), idempotency keys (D1), readiness (security table), the metrics cache (M5),
shutdown ordering (M3), pagination and the reaper end to end."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from dispatchboard.api import app as app_module
from dispatchboard.api import create_app
from dispatchboard.client import DispatchClient
from dispatchboard.clock import FakeClock
from dispatchboard.service import DispatchService
from dispatchboard.storage.sqlite import SqliteRepository

from .test_api import auth, create, make_settings

INT64_OVER = str(2**63)


@pytest.fixture
def api_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def client(db_path: str, api_clock: FakeClock) -> Iterator[TestClient]:
    app = create_app(make_settings(db_path), clock=api_clock, start_background=False)
    with TestClient(app) as c:
        yield c


def _blocks(text: str) -> list[dict[str, str]]:
    out = []
    for block in text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in fields:
            out.append(fields)
    return out


def test_stream_prefers_the_newer_of_after_and_last_event_id(client: TestClient) -> None:
    for i in range(5):
        create(client, f"t{i}")
    headers = {"Last-Event-ID": "3", **auth("worker-a")}
    with client.stream("GET", "/events/stream?after=1&max_events=1", headers=headers) as r:
        assert [b["id"] for b in _blocks("".join(r.iter_text()))] == ["4"]
    headers = {"Last-Event-ID": "2", **auth("worker-a")}
    with client.stream("GET", "/events/stream?after=4&max_events=1", headers=headers) as r:
        assert [b["id"] for b in _blocks("".join(r.iter_text()))] == ["5"]
    headers = {"Last-Event-ID": "garbage", **auth("worker-a")}
    with client.stream("GET", "/events/stream?after=0&max_events=1", headers=headers) as r:
        assert [b["id"] for b in _blocks("".join(r.iter_text()))] == ["1"]


def test_stream_announces_its_cursor_even_before_any_event(client: TestClient) -> None:
    with client.stream("GET", "/events/stream?after=0&max_events=1", headers=auth("worker-a")) as r:
        create(client, "first")
        text = "".join(r.iter_text())
    assert text.startswith("retry: 2000\nid: 0\n\n")


def test_board_snapshot_returns_columns_counts_and_cursor(client: TestClient) -> None:
    empty = client.get("/api/board", headers=auth("worker-a")).json()
    assert empty["cursor"] == 0  # an empty board still has a usable cursor
    a = create(client, "alpha", labels=["sim"])
    create(client, "beta")
    client.post(f"/api/tasks/{a['id']}/claim", headers=auth("worker-a"))
    snap = client.get("/api/board", headers=auth("worker-a")).json()
    by = {c["status"]: c for c in snap["columns"]}
    assert [t["title"] for t in by["queued"]["items"]] == ["beta"]
    assert [t["title"] for t in by["running"]["items"]] == ["alpha"]
    assert snap["counts"] == {"queued": 1, "running": 1, "blocked": 0, "done": 0, "failed": 0}
    assert (
        snap["cursor"]
        == client.get("/api/summary", headers=auth("worker-a")).json()["last_event_id"]
    )
    hidden = client.get("/api/board?exclude_label=sim", headers=auth("worker-a")).json()
    assert sum(c["total"] for c in hidden["columns"]) == 1


def test_task_detail_has_a_cursor_and_bounded_history(client: TestClient) -> None:
    task = create(client)
    claimed = client.post(f"/api/tasks/{task['id']}/claim", headers=auth("worker-a")).json()
    for i in range(7):
        client.post(
            f"/api/tasks/{task['id']}/report",
            json={"type": "note", "generation": claimed["generation"], "text": f"n{i}"},
            headers=auth("worker-a"),
        )
    detail = client.get(f"/api/tasks/{task['id']}?events_limit=3", headers=auth("worker-a"))
    body = detail.json()
    assert detail.headers["brief-revision"] == "1"  # the ETag describes the whole detail
    assert [e["data"]["text"] for e in body["events"]] == ["n4", "n5", "n6"]
    assert body["events_total"] == 10
    assert body["cursor"] == 10
    assert (
        client.get(
            f"/api/tasks/{task['id']}?events_limit=501", headers=auth("worker-a")
        ).status_code
        == 422
    )
    page = client.get(f"/api/tasks/{task['id']}/events?limit=4", headers=auth("worker-a")).json()
    assert [e["id"] for e in page["items"]] == [1, 2, 3, 4]
    assert page["next_after"] == 4
    rest = client.get(
        f"/api/tasks/{task['id']}/events?after=8&limit=4", headers=auth("worker-a")
    ).json()
    assert [e["id"] for e in rest["items"]] == [9, 10]
    assert rest["next_after"] is None
    revs = client.get(f"/api/tasks/{task['id']}/revisions", headers=auth("worker-a")).json()
    assert (revs["total"], revs["next_after"]) == (1, None)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", f"/api/tasks/{INT64_OVER}", None),
        ("GET", "/api/tasks/0", None),
        ("GET", f"/api/tasks?offset={INT64_OVER}", None),
        ("GET", f"/events/stream?after={INT64_OVER}", None),
        ("GET", f"/api/tasks/1/events?after={INT64_OVER}", None),
        ("POST", "/api/tasks/1/renew", {"generation": 2**63}),
        ("POST", "/api/tasks/1/report", {"type": "progress", "generation": -1}),
        ("POST", "/api/tasks/1/claim", {"ttl_seconds": 1e300}),
        ("POST", "/api/tasks/1/ack", {"generation": 1, "revision": 2**63}),
    ],
)
def test_out_of_range_numbers_are_validation_problems(
    client: TestClient, method: str, path: str, body: Any
) -> None:
    create(client)
    res = client.request(method, path, json=body, headers=auth("worker-a"))
    assert res.status_code == 422, res.text
    assert res.json()["type"] == "/problems/validation-failed"


def test_huge_last_event_id_is_ignored(client: TestClient) -> None:
    create(client)
    headers = {"Last-Event-ID": INT64_OVER, **auth("worker-a")}
    with client.stream("GET", "/events/stream?after=0&max_events=1", headers=headers) as r:
        assert [b["id"] for b in _blocks("".join(r.iter_text()))] == ["1"]


def test_revisions_need_an_expected_revision(client: TestClient) -> None:
    task = create(client)
    url = f"/api/tasks/{task['id']}/revisions"
    missing = client.post(url, json={"title": "t", "body": "x"}, headers=auth("planner"))
    assert missing.status_code == 428
    assert missing.json()["type"] == "/problems/precondition-required"
    ok = client.post(
        url, json={"title": "t", "body": "x"}, headers={"If-Match": '"1"', **auth("planner")}
    )
    assert ok.status_code == 201
    stale = client.post(
        url, json={"title": "t2", "body": "body", "expected_revision": 1}, headers=auth("planner")
    )
    assert stale.status_code == 409
    assert stale.json()["type"] == "/problems/revision-conflict"
    assert stale.json()["current_revision"] == 2
    bad = client.post(
        url, json={"title": "t", "body": "y"}, headers={"If-Match": "*", **auth("planner")}
    )
    assert bad.status_code == 422
    clash = client.post(
        url,
        json={"title": "t", "body": "y", "expected_revision": 2},
        headers={"If-Match": '"1"', **auth("planner")},
    )
    assert clash.status_code == 422


def test_ack_and_stale_revision_over_http(client: TestClient) -> None:
    task = create(client)
    claimed = client.post(f"/api/tasks/{task['id']}/claim", headers=auth("worker-a")).json()
    gen = claimed["generation"]
    assert (claimed["claimed_revision"], claimed["needs_ack"]) == (1, False)
    client.post(
        f"/api/tasks/{task['id']}/revisions",
        json={"title": "t", "body": "changed", "expected_revision": 1},
        headers=auth("planner"),
    )
    assert client.get(f"/api/tasks/{task['id']}", headers=auth("worker-a")).json()["needs_ack"]
    done = {"type": "status", "generation": gen, "status": "done", "revision": 1}
    stale = client.post(f"/api/tasks/{task['id']}/report", json=done, headers=auth("worker-a"))
    assert stale.status_code == 409
    assert stale.json()["type"] == "/problems/stale-revision"
    acked = client.post(
        f"/api/tasks/{task['id']}/ack",
        json={"generation": gen, "revision": 2},
        headers=auth("worker-a"),
    )
    assert acked.json()["claimed_revision"] == 2
    assert acked.json()["generation"] == gen + 1
    old = client.post(
        f"/api/tasks/{task['id']}/report", json={**done, "revision": 2}, headers=auth("worker-a")
    )
    assert old.status_code == 409  # prepared with the pre-ack generation: fenced
    assert old.json()["type"] == "/problems/fence-rejected"
    done.update(revision=2, generation=gen + 1)
    ok = client.post(f"/api/tasks/{task['id']}/report", json=done, headers=auth("worker-a"))
    assert ok.json()["status"] == "done"
    assert ok.json()["acceptance_state"] == "unreviewed"


def test_review_over_http(client: TestClient) -> None:
    task = create(client, acceptance="checker:summary-mentions-tests")
    gen = client.post(f"/api/tasks/{task['id']}/claim", headers=auth("worker-a")).json()[
        "generation"
    ]
    done = {
        "type": "status",
        "generation": gen,
        "status": "done",
        "message": "tests green",
        "revision": 1,
    }
    assert (
        client.post(f"/api/tasks/{task['id']}/report", json=done, headers=auth("worker-a")).json()[
            "acceptance_state"
        ]
        == "pending"
    )
    assert (
        client.post(f"/api/tasks/{task['id']}/check", headers=auth("worker-a")).status_code == 403
    )
    missing = client.post(f"/api/tasks/{task['id']}/check", headers=auth("planner"))
    assert missing.status_code == 428
    completion = client.get(f"/api/tasks/{task['id']}", headers=auth("planner")).json()[
        "completion_event_id"
    ]
    checked = client.post(
        f"/api/tasks/{task['id']}/check",
        json={"expected_completion": completion},
        headers=auth("planner"),
    ).json()
    # an evidence observation, not a verdict: the review slot stays free (ADR-028)
    assert checked["review_method"] is None
    assert checked["evidence_state"] == "accepted"
    assert checked["verified"] is False
    assert checked["acceptance_state"] == "pending"
    other = create(client, "other")
    res = client.post(
        f"/api/tasks/{other['id']}/review",
        json={"verdict": "accepted", "reason": "x", "expected_completion": 1},
        headers=auth("planner"),
    )
    assert res.status_code == 409  # not done yet


def test_idempotency_key_header(client: TestClient) -> None:
    headers = {"Idempotency-Key": "create-1", **auth("planner")}
    first = client.post("/api/tasks", json={"title": "once"}, headers=headers)
    again = client.post("/api/tasks", json={"title": "once"}, headers=headers)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.headers["idempotent-replayed"] == "true"
    assert first.json()["id"] == again.json()["id"]
    assert client.get("/api/tasks", headers=auth("planner")).json()["total"] == 1
    reused = client.post("/api/tasks", json={"title": "different"}, headers=headers)
    assert reused.status_code == 422
    assert reused.json()["type"] == "/problems/idempotency-key-reused"
    task_id = first.json()["id"]
    force = {"Idempotency-Key": "force-1", **auth("planner")}
    body = {"reason": "assign", "agent": "worker-b"}
    one = client.post(f"/api/tasks/{task_id}/force", json=body, headers=force).json()
    two = client.post(f"/api/tasks/{task_id}/force", json=body, headers=force)
    assert two.headers["idempotent-replayed"] == "true"
    assert one["generation"] == two.json()["generation"] == 1


def test_sdk_retries_a_timed_out_create_without_duplicating_it(db_path: str) -> None:
    app = create_app(make_settings(db_path), start_background=False)
    with TestClient(app) as http:
        calls: list[str] = []

        class FlakyTransport(httpx.BaseTransport):
            """Delivers the first request to the server, then pretends the answer was lost."""

            def handle_request(self, request: httpx.Request) -> httpx.Response:
                calls.append(request.headers.get("idempotency-key", ""))
                response = http.request(
                    request.method,
                    request.url.path,
                    headers=dict(request.headers),
                    content=request.content,
                )
                if len(calls) == 1:
                    raise httpx.ReadTimeout("lost the response", request=request)
                return httpx.Response(
                    response.status_code, headers=response.headers, content=response.content
                )

        sdk = DispatchClient(
            "http://board.invalid",
            "tok-manager",
            transport=FlakyTransport(),
            retry_backoff=0,
        )
        task = sdk.create_task("survives a timeout", "b")
        assert len(calls) == 2
        assert calls[0] == calls[1] != ""
        listed = http.get("/api/tasks", headers=auth("planner")).json()
        assert [t["id"] for t in listed["items"]] == [task["id"]]


def test_readiness_failure_is_generic_and_logged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, app_log: list[logging.LogRecord]
) -> None:
    def broken() -> int:
        raise RuntimeError("disk at /secret/location is gone")

    service: DispatchService = client.app.state.service  # type: ignore[attr-defined]
    monkeypatch.setattr(service.repo, "schema_version", broken)
    res = client.get("/readyz")
    assert res.status_code == 503
    assert "secret" not in res.text
    assert res.json()["detail"] == "the service is not ready"
    assert any("readiness" in r.getMessage() for r in app_log)


def test_metrics_are_computed_once_per_cursor(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    real = app_module.compute_metrics

    def counting(events: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return real(events, **kwargs)

    monkeypatch.setattr(app_module, "compute_metrics", counting)
    create(client)
    first = client.get("/api/metrics", headers=auth("planner")).json()
    second = client.get("/api/metrics", headers=auth("planner")).json()
    assert (first, calls) == (second, 1)
    create(client, "another")
    third = client.get("/api/metrics", headers=auth("planner")).json()
    assert calls == 2
    assert third["last_event_id"] == 2


def test_metrics_cache_never_serves_an_older_report_than_it_saw(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent requests: each answer covers at least the events committed before it began."""
    real = app_module.compute_metrics

    def slow(events: Any, **kwargs: Any) -> Any:
        time.sleep(0.05)
        return real(events, **kwargs)

    monkeypatch.setattr(app_module, "compute_metrics", slow)
    report = client.app.state.metrics_report  # type: ignore[attr-defined]
    service: DispatchService = client.app.state.service  # type: ignore[attr-defined]
    results: list[tuple[int, int]] = []

    def reader() -> None:
        before = service.repo.max_event_id()
        results.append((before, report().last_event_id))

    for i in range(4):
        create(client, f"t{i}")
        threads = [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert results
    assert all(seen >= before for before, seen in results)


def test_background_reaper_expires_and_requeues(db_path: str) -> None:
    clock = FakeClock()
    app = create_app(make_settings(db_path, reaper_interval=0.02), clock=clock)
    with TestClient(app) as c:
        task = create(c)
        claim = c.post(
            f"/api/tasks/{task['id']}/claim", json={"ttl_seconds": 5}, headers=auth("worker-a")
        )
        assert claim.status_code == 200, claim.text
        assert claim.json()["status"] == "running"
        assert c.get(f"/api/tasks/{task['id']}", headers=auth("worker-a")).json()["status"] == (
            "running"
        )
        clock.advance(6)
        deadline = time.time() + 5
        detail: dict[str, Any] = {}
        while time.time() < deadline:
            detail = c.get(f"/api/tasks/{task['id']}", headers=auth("worker-a")).json()
            if detail["status"] == "queued":
                break
            time.sleep(0.05)
        assert detail["status"] == "queued"
        expiries = [e for e in detail["events"] if e["type"] == "lease_expired"]
        assert len(expiries) == 1
        assert expiries[0]["data"]["observed_by"] == "reaper"
        assert expiries[0]["data"]["holder"] == "worker-a"


def test_shutdown_waits_for_the_reaper_before_closing_the_database(
    db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    started = threading.Event()

    def slow_pass(self: DispatchService, limit: int = 100) -> list[int]:
        started.set()
        time.sleep(0.5)  # a pass still waiting for the write lock when shutdown begins
        self.repo.max_event_id()  # touches the connection
        order.append("pass finished")
        return []

    real_close = SqliteRepository.close

    def close(self: SqliteRepository) -> None:
        order.append("closed")
        real_close(self)

    monkeypatch.setattr(DispatchService, "reap_expired", slow_pass)
    monkeypatch.setattr(SqliteRepository, "close", close)
    app = create_app(make_settings(db_path, reaper_interval=10))
    with TestClient(app):
        assert started.wait(5)
    assert order == ["pass finished", "closed"]


def test_an_app_that_cannot_be_created_closes_the_database_it_opened(
    db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No lifespan will ever run for it, so create_app itself closes what it opened (Windows
    refuses to delete a file that is still open)."""
    closed: list[SqliteRepository] = []
    real_close = SqliteRepository.close

    def close(self: SqliteRepository) -> None:
        closed.append(self)
        real_close(self)

    monkeypatch.setattr(SqliteRepository, "close", close)
    with pytest.raises(ValueError, match="default_ttl"):
        create_app(make_settings(db_path, default_ttl=10, max_ttl=5), start_background=False)
    assert len(closed) == 1
    Path(db_path).unlink()
