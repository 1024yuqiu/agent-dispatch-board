"""A real streaming test: uvicorn on a loopback port, a live subscription, commits made while
subscribed, heartbeats, a reconnect with both cursors, and the client going away."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Iterator

import httpx
import pytest
import uvicorn

from dispatchboard.api import create_app

from .test_api import auth, make_settings

PORT = int(os.environ.get("DISPATCH_TEST_PORT", "18765"))
URL = f"http://127.0.0.1:{PORT}"


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not _port_free(PORT), reason=f"port {PORT} is busy"),
]


@pytest.fixture
def live_server(db_path: str) -> Iterator[str]:
    settings = make_settings(db_path, sse_poll_interval=0.02, sse_heartbeat=0.2)
    app = create_app(settings, start_background=False)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        assert time.time() < deadline, "server did not start"
        time.sleep(0.05)
    try:
        yield URL
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def _create(title: str) -> int:
    res = httpx.post(f"{URL}/api/tasks", json={"title": title}, headers=auth("planner"))
    res.raise_for_status()
    return int(res.json()["id"])


def _read_until(
    lines: Iterator[str], want: int, timeout: float = 10.0
) -> tuple[list[str], list[str]]:
    """Collect ``id:`` values and comment lines until ``want`` ids were seen."""
    ids: list[str] = []
    comments: list[str] = []
    deadline = time.time() + timeout
    for line in lines:
        if line.startswith("id: "):
            ids.append(line[4:])
        elif line.startswith(":"):
            comments.append(line)
        if len(ids) >= want or time.time() > deadline:
            break
    return ids, comments


def test_live_subscription_receives_commits_and_heartbeats(live_server: str) -> None:
    with (
        httpx.Client(timeout=httpx.Timeout(10.0, read=10.0)) as client,
        client.stream("GET", f"{live_server}/events/stream?after=0", headers=auth("worker-a")) as r,
    ):
        assert r.status_code == 200
        lines = r.iter_lines()
        ids, _ = _read_until(lines, 1)
        assert ids == ["0"]  # the stream announces its starting cursor
        # nothing happens for a while: heartbeats keep the connection alive
        _, comments = _read_until(lines, 99, timeout=0.6)
        assert ": keep-alive" in comments
        # commits made while subscribed arrive live, in order
        threading.Thread(target=lambda: [_create(f"t{i}") for i in range(3)]).start()
        ids, _ = _read_until(lines, 3)
        assert ids == ["1", "2", "3"]


def test_reconnect_resumes_after_the_newer_cursor(live_server: str) -> None:
    for i in range(4):
        _create(f"t{i}")
    headers = {"Last-Event-ID": "3", **auth("worker-a")}
    with (
        httpx.Client(timeout=10.0) as client,
        client.stream("GET", f"{live_server}/events/stream?after=1", headers=headers) as r,
    ):
        ids, _ = _read_until(r.iter_lines(), 2)
    assert ids == ["3", "4"]  # cursor line, then the first event after id 3


def test_server_survives_clients_that_go_away(live_server: str) -> None:
    for _ in range(5):
        with (
            httpx.Client(timeout=5.0) as client,
            client.stream("GET", f"{live_server}/events/stream", headers=auth("worker-a")) as r,
        ):
            next(r.iter_lines())
    _create("after the disconnects")
    assert httpx.get(f"{live_server}/healthz").json() == {"status": "ok"}
    with (
        httpx.Client(timeout=10.0) as client,
        client.stream("GET", f"{live_server}/events/stream?after=0", headers=auth("worker-a")) as r,
    ):
        ids, _ = _read_until(r.iter_lines(), 2)
    assert ids == ["0", "1"]
