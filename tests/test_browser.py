"""Optional end-to-end test in a real browser (Chromium through Playwright for Python).

Skipped unless Playwright and its Chromium build are installed into the project:

    uv sync --group browser
    PLAYWRIGHT_BROWSERS_PATH=.cache/ms-playwright uv run playwright install chromium
    uv run pytest -m browser

It starts ``dispatch serve --demo`` on 127.0.0.1, opens the board, a task with a revision diff,
the Agents page and the Chinese UI, watches a live update arrive, checks a navigation race and a
failed refresh, renders the animated chaos SVG, and fails on any console error. Screenshots go to
``screenshots/`` (git-ignored).
"""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from dispatchboard.auth import demo_token

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / "screenshots"
PORT = int(os.environ.get("DISPATCH_TEST_PORT", "18765"))
URL = f"http://127.0.0.1:{PORT}"
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(ROOT / ".cache" / "ms-playwright"))

sync_api = pytest.importorskip("playwright.sync_api", reason="playwright is not installed")
pytestmark = [pytest.mark.browser, pytest.mark.slow]


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with sync_api.sync_playwright() as p:
        try:
            chromium = p.chromium.launch()
        except Exception as exc:  # no browser build, or missing system libraries
            pytest.skip(f"Chromium cannot start: {str(exc).splitlines()[0]}")
        try:
            yield chromium
        finally:
            chromium.close()


@pytest.fixture(scope="module")
def board_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    if not _port_free(PORT):
        pytest.skip(f"port {PORT} is busy")
    cwd = tmp_path_factory.mktemp("browser-demo")
    log = (cwd / "server.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "dispatchboard",
            "serve",
            "--demo",
            "--seed-tasks",
            "300",
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
            "--quiet",
            "--reaper-interval",
            "0.5",
        ],
        cwd=cwd,
        stdout=log,
        stderr=subprocess.STDOUT,
        env=dict(os.environ, DISPATCH_LOG_LEVEL="WARNING"),
    )
    try:
        deadline = time.time() + 90
        while True:
            try:
                if httpx.get(f"{URL}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if proc.poll() is not None or time.time() > deadline:
                raise RuntimeError((cwd / "server.log").read_text(encoding="utf-8")[-2000:])
            time.sleep(0.3)
        yield URL
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
        log.close()


def _manager() -> httpx.Client:
    return httpx.Client(
        base_url=URL, headers={"Authorization": f"Bearer {demo_token('planner')}"}, timeout=10
    )


def _page(browser: Any, errors: list[str]) -> Any:
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))

    def console(msg: Any) -> None:
        if msg.type == "error" and "Failed to load resource" not in msg.text:
            errors.append(f"console: {msg.text}")

    page.on("console", console)
    return page


def test_the_ui_in_a_real_browser(browser: Any, board_server: str) -> None:
    SHOTS.mkdir(exist_ok=True)
    errors: list[str] = []
    page = _page(browser, errors)
    page.goto(f"{board_server}/#/board")
    page.wait_for_selector(".column .card")
    assert page.locator(".column").count() == 5
    page.wait_for_function("document.getElementById('live').classList.contains('on')")
    page.screenshot(path=str(SHOTS / "board.png"))

    # a live update arrives: a task created through the API shows up without a reload
    with _manager() as api:
        title = f"Browser check {time.time_ns()}"
        created = api.post("/api/tasks", json={"title": title, "body": "first version"}).json()
        page.wait_for_selector(f".card:has-text('{title}')", timeout=15000)
        api.post(
            f"/api/tasks/{created['id']}/revisions",
            json={
                "title": title,
                "body": "second version\nwith a new line",
                "expected_revision": 1,
            },
        ).raise_for_status()
        other = api.post("/api/tasks", json={"title": f"{title} (other)", "body": "x"}).json()

    # a task with a revision diff
    page.goto(f"{board_server}/#/task/{created['id']}")
    page.wait_for_selector(".diff .add")
    assert "second version" in page.locator(".diff").inner_text()
    page.screenshot(path=str(SHOTS / "task-diff.png"), full_page=True)

    # a stale response of the previous route is dropped (navigation race): the first task's
    # response is held back while the page itself moves on to the second task
    page.goto(f"{board_server}/#/board")
    page.wait_for_selector(".column .card")
    held: list[str] = []

    def slow(route: Any) -> None:
        held.append(route.request.url)
        time.sleep(1.5)  # the browser keeps running: it navigates and renders the other task
        with contextlib.suppress(Exception):  # the new view may have aborted the request
            route.continue_()

    page.route(f"**/api/tasks/{created['id']}?*", slow)
    page.evaluate(
        f"location.hash = '#/task/{created['id']}';"
        f" setTimeout(() => {{ location.hash = '#/task/{other['id']}'; }}, 300);"
    )
    page.wait_for_timeout(2500)
    assert held, "the first task's response was not held"
    assert f"#{other['id']}" in page.locator("h2").inner_text()
    page.unroute(f"**/api/tasks/{created['id']}?*")

    # a failed board refresh keeps the board and recovers
    page.goto(f"{board_server}/#/board")
    page.wait_for_selector(".column .card")

    def is_board(url: str) -> bool:
        return "/api/board" in url

    page.route(is_board, lambda route: route.fulfill(status=503, body="down for a moment"))
    with _manager() as api:
        api.post("/api/tasks", json={"title": "trigger a refresh", "body": ""}).raise_for_status()
    page.wait_for_selector("#banner", timeout=15000)
    assert page.locator(".column").count() == 5
    page.screenshot(path=str(SHOTS / "board-refresh-failed.png"))
    page.unroute(is_board)
    page.wait_for_selector("#banner", state="detached", timeout=15000)
    assert page.locator(".column .card").count() > 0

    # the Agents page
    page.goto(f"{board_server}/#/agents")
    page.wait_for_selector("table.metrics")
    page.wait_for_selector(".charts svg")
    assert "null" not in page.locator("#app").inner_text().split()
    page.screenshot(path=str(SHOTS / "agents.png"), full_page=True)

    # the Chinese UI
    page.goto(f"{board_server}/#/board")
    page.wait_for_selector(".column .card")
    page.click("#lang-btn")
    page.wait_for_function("document.documentElement.lang === 'zh-CN'")
    assert "看板" in page.locator(".nav").inner_text()
    assert page.locator("#live-label").inner_text() == "实时"  # translated, still live
    assert "requeue" not in page.locator("#board-summary").inner_text()  # values too
    page.screenshot(path=str(SHOTS / "board-zh.png"))
    page.click("#lang-btn")
    page.close()
    assert errors == []


def _task_with_events(api: httpx.Client, title: str, total: int) -> int:
    """A finished task (the demo crew only claims queued work) with exactly ``total`` events."""
    task_id = int(api.post("/api/tasks", json={"title": title, "body": "x"}).json()["id"])
    gen = api.post(f"/api/tasks/{task_id}/claim").json()["generation"]
    api.post(
        f"/api/tasks/{task_id}/report",
        json={"type": "status", "generation": gen, "status": "done", "revision": 1},
    ).raise_for_status()  # created, claimed, running, done, released: 5 events
    for i in range(total - 5):  # manager comments
        api.post(
            f"/api/tasks/{task_id}/report", json={"type": "note", "text": f"note {i}"}
        ).raise_for_status()
    return task_id


def test_history_pagination_in_a_real_browser(browser: Any, board_server: str) -> None:
    """R13: the 201st event never opens a gap, pagination never resurrects an old route, and a
    failed load of another task never shows the previous task."""
    errors: list[str] = []
    page = _page(browser, errors)
    with _manager() as api:
        long = _task_with_events(api, f"Long history {time.time_ns()}", 200)
        other = int(api.post("/api/tasks", json={"title": "Other", "body": "y"}).json()["id"])

    page.goto(f"{board_server}/#/task/{long}")
    page.wait_for_selector("#load-older")
    assert "100 of 200" in page.locator("#timeline-head").inner_text()
    page.click("#load-older")
    page.wait_for_function(
        "document.getElementById('timeline-head').textContent.includes('200 of 200')"
    )
    assert page.locator("#load-older").count() == 0
    with _manager() as api:  # event 201: the newest page now starts at the 102nd event
        api.post(f"/api/tasks/{long}/report", json={"type": "note", "text": "the 201st"})
    page.wait_for_function(
        "document.getElementById('timeline-head').textContent.includes('201 of 201')",
        timeout=15000,
    )
    assert page.locator(".timeline li:not(.t-revised)").count() == 201
    page.screenshot(path=str(SHOTS / "task-history-complete.png"))

    # a slow "load older" of the first task must not bring it back after navigating away
    page.reload()  # a fresh page: only the newest events are loaded again
    page.wait_for_selector("#load-older")

    def slow(route: Any) -> None:
        time.sleep(1.5)
        with contextlib.suppress(Exception):
            route.continue_()

    page.route("**/api/tasks/*events_before*", slow)
    page.click("#load-older")
    page.evaluate(f"location.hash = '#/task/{other}'")
    page.wait_for_timeout(2500)
    assert f"#{other} Other" in page.locator("h2").inner_text()
    page.unroute("**/api/tasks/*events_before*")

    # a failed load of another task shows the error, not the previous task
    page.route(f"**/api/tasks/{long}?*", lambda route: route.fulfill(status=503, body="down"))
    page.evaluate(f"location.hash = '#/task/{long}'")
    page.wait_for_selector(".empty.error", timeout=10000)
    assert page.locator(".detail-grid").count() == 0
    page.unroute(f"**/api/tasks/{long}?*")
    page.close()
    assert errors == []


def test_the_chaos_recording_renders(browser: Any) -> None:
    SHOTS.mkdir(exist_ok=True)
    errors: list[str] = []
    page = _page(browser, errors)
    page.goto((ROOT / "docs" / "img" / "chaos-demo.svg").as_uri())
    page.wait_for_timeout(1500)
    page.screenshot(path=str(SHOTS / "chaos-demo-early.png"))
    page.wait_for_timeout(6000)
    page.screenshot(path=str(SHOTS / "chaos-demo-late.png"))
    assert page.locator("svg").count() >= 1
    page.close()
    assert errors == []
