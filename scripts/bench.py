"""Measure the board's limits on this machine.

    uv run python scripts/bench.py --port 18765

Four measurements, printed as Markdown:

1. claim latency (HTTP round trip, p50/p95/p99) with N worker processes claiming at once;
2. reaper delay: how long after a lease's deadline the reaper records ``lease_expired``;
3. SSE lag: from the commit timestamp of an event to its arrival on a live stream;
4. task-detail read time as one task's event log grows (bounded detail vs. the full history).

1-3 run against a private server (temporary database, demo tokens) on the given loopback port;
4 runs in-process on a temporary database. Numbers depend on the disk and CPU; see
docs/benchmarks.md for one recorded run.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import platform
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dispatchboard.auth import CHAOS_WORKERS, DEMO_MANAGER, demo_token  # noqa: E402
from dispatchboard.clock import FakeClock, from_iso  # noqa: E402
from dispatchboard.evals import percentile  # noqa: E402
from dispatchboard.models import Actor, Role  # noqa: E402
from dispatchboard.service import DispatchService  # noqa: E402
from dispatchboard.sim.chaos import private_server  # noqa: E402
from dispatchboard.storage.sqlite import SqliteRepository  # noqa: E402


def _pcts(samples: list[float]) -> dict[str, float]:
    return {
        "n": len(samples),
        "p50": round(percentile(samples, 50) or 0.0, 2),
        "p95": round(percentile(samples, 95) or 0.0, 2),
        "p99": round(percentile(samples, 99) or 0.0, 2),
        "max": round(max(samples) if samples else 0.0, 2),
    }


def _claimer(url: str, token: str, task_ids: list[int], start: Any, out: Any) -> None:
    latencies: list[float] = []
    with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}) as http:
        start.wait(timeout=60)
        for task_id in task_ids:
            t0 = time.perf_counter()
            res = http.post(f"/api/tasks/{task_id}/claim", json={"ttl_seconds": 600})
            latencies.append((time.perf_counter() - t0) * 1000)
            if res.status_code not in (200, 409):
                raise RuntimeError(res.text)
    out.put(latencies)


def bench_claims(url: str, procs: list[int], per_proc: int) -> dict[str, Any]:
    results: dict[str, Any] = {}
    manager = httpx.Client(
        base_url=url, headers={"Authorization": f"Bearer {demo_token(DEMO_MANAGER)}"}
    )
    ctx = mp.get_context("spawn")
    for n in procs:
        ids = [
            manager.post("/api/tasks", json={"title": f"bench {n}-{i}"}).json()["id"]
            for i in range(n * per_proc)
        ]
        start = ctx.Event()
        out = ctx.Queue()
        workers = [
            ctx.Process(
                target=_claimer,
                args=(
                    url,
                    demo_token(CHAOS_WORKERS[i % len(CHAOS_WORKERS)]),
                    ids[i::n],
                    start,
                    out,
                ),
            )
            for i in range(n)
        ]
        for w in workers:
            w.start()
        time.sleep(1.0)  # let every process import and connect
        t0 = time.perf_counter()
        start.set()
        samples: list[float] = []
        for _ in workers:
            samples.extend(out.get(timeout=300))
        elapsed = time.perf_counter() - t0
        for w in workers:
            w.join(timeout=30)
        results[str(n)] = {**_pcts(samples), "claims_per_second": round(len(samples) / elapsed, 1)}
    manager.close()
    return results


def bench_reaper(url: str, count: int) -> dict[str, Any]:
    token = demo_token(CHAOS_WORKERS[0])
    with httpx.Client(base_url=url) as http:
        mgr = {"Authorization": f"Bearer {demo_token(DEMO_MANAGER)}"}
        ids = [
            http.post("/api/tasks", json={"title": f"reap {i}"}, headers=mgr).json()["id"]
            for i in range(count)
        ]
        for task_id in ids:
            http.post(
                f"/api/tasks/{task_id}/claim",
                json={"ttl_seconds": 1},
                headers={"Authorization": f"Bearer {token}"},
            )
        time.sleep(4)
        delays = []
        for task_id in ids:
            events = http.get(f"/api/tasks/{task_id}/events", headers=mgr).json()["items"]
            expired = [e for e in events if e["type"] == "lease_expired"]
            if expired:
                e = expired[0]
                delays.append(
                    (from_iso(e["ts"]) - from_iso(e["data"]["expired_at"])).total_seconds() * 1000
                )
    return _pcts(delays)


def bench_sse(url: str, count: int) -> dict[str, Any]:
    mgr = {"Authorization": f"Bearer {demo_token(DEMO_MANAGER)}"}
    lags: list[float] = []
    ready = threading.Event()
    with httpx.Client(base_url=url, timeout=httpx.Timeout(30.0, read=30.0)) as http:
        cursor = http.get("/api/summary", headers=mgr).json()["last_event_id"]

        def writer() -> None:
            ready.wait(10)
            with httpx.Client(base_url=url) as w:
                for i in range(count):
                    w.post("/api/tasks", json={"title": f"sse {i}"}, headers=mgr)
                    time.sleep(0.02)

        threading.Thread(target=writer, daemon=True).start()
        with http.stream("GET", f"/events/stream?after={cursor}", headers=mgr) as r:
            for line in r.iter_lines():
                ready.set()
                if line.startswith("data: "):
                    received = time.time()
                    event = json.loads(line[6:])
                    lags.append((received - from_iso(event["ts"]).timestamp()) * 1000)
                    if len(lags) >= count:
                        break
    return _pcts(lags)


def bench_detail(sizes: list[int]) -> dict[str, Any]:
    results: dict[str, Any] = {}
    manager = Actor("planner", Role.MANAGER)
    with tempfile.TemporaryDirectory() as tmp:
        repo = SqliteRepository(Path(tmp) / "detail.db")
        svc = DispatchService(repo, FakeClock())
        task_id = svc.create_task(manager, "a long history", "b").id
        have = 1
        for size in sizes:
            for i in range(have, size):
                svc.add_note(manager, task_id, None, f"note {i}")
            have = size
            bounded, full = [], []
            for _ in range(15):
                t0 = time.perf_counter()
                svc.get_task_detail(task_id)
                bounded.append((time.perf_counter() - t0) * 1000)
                t0 = time.perf_counter()
                svc.get_events(task_id)
                full.append((time.perf_counter() - t0) * 1000)
            results[str(size)] = {
                "detail_ms_p50": round(statistics.median(bounded), 2),
                "full_history_ms_p50": round(statistics.median(full), 2),
            }
        repo.close()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--procs", default="1,4,16")
    parser.add_argument("--claims", type=int, default=100, help="claims per process")
    parser.add_argument("--reap", type=int, default=50)
    parser.add_argument("--sse", type=int, default=100)
    parser.add_argument("--events", default="1000,10000,50000")
    parser.add_argument("--json", help="also write the raw numbers here")
    args = parser.parse_args()

    url = f"http://127.0.0.1:{args.port}"
    report: dict[str, Any] = {
        "machine": f"{os.cpu_count()} CPU, {platform.system()} {platform.machine()},"
        f" Python {platform.python_version()}",
    }
    with private_server(url) as live:
        report["claims"] = bench_claims(live, [int(p) for p in args.procs.split(",")], args.claims)
        report["reaper"] = bench_reaper(live, args.reap)
        report["sse"] = bench_sse(live, args.sse)
    report["detail"] = bench_detail([int(s) for s in args.events.split(",")])

    print(f"machine: {report['machine']}\n")
    print("| Concurrent processes | Claims | p50 ms | p95 ms | p99 ms | max ms | claims/s |")
    print("|---:|---:|---:|---:|---:|---:|---:|")
    for n, r in report["claims"].items():
        cells = [n, r["n"], r["p50"], r["p95"], r["p99"], r["max"], r["claims_per_second"]]
        print("| " + " | ".join(str(c) for c in cells) + " |")
    r = report["reaper"]
    stats = f"p50 {r['p50']}, p95 {r['p95']}, max {r['max']}"
    print(f"\nreaper delay after the deadline (ms, n={r['n']}): {stats}")
    r = report["sse"]
    stats = f"p50 {r['p50']}, p95 {r['p95']}, max {r['max']}"
    print(f"SSE lag from commit to client (ms, n={r['n']}): {stats}")
    print("\n| Events on the task | Detail (newest 100) p50 ms | Full history p50 ms |")
    print("|---:|---:|---:|")
    for size, r in report["detail"].items():
        print(f"| {int(size):,} | {r['detail_ms_p50']} | {r['full_history_ms_p50']} |")
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
