"""The chaos scenario: concurrent claims, a stop-the-world pause, a takeover and a fenced write.

The verdict has two parts, reported separately:

* **safety** (:func:`~dispatchboard.sim.invariants.check_invariants` on the server's own log and
  task snapshots): if any check fails the board broke a guarantee -> ``safety_violation``;
* **scenario postconditions**: the experiment actually happened as designed (every agent exited
  cleanly, the race had one winner, the rescuer took over and finished, both of the sleeper's
  stale writes were fenced, the final states are as expected). If one fails while safety holds,
  the run proves nothing either way -> ``incomplete``.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import queue as queue_mod
import secrets
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, TextIO
from urllib.parse import urlparse

import httpx

from ..auth import CHAOS_WORKERS, DEMO_MANAGER, demo_token
from ..client import DispatchClient
from ..clock import from_iso
from ..textsafe import safe_text
from .agent import AgentSpec, run_agent
from .invariants import Check, all_ok, check_invariants

Outcome = Literal["ok", "safety_violation", "incomplete"]

_PALETTE = ("36", "35", "33", "34", "32", "96", "95", "93")
_OUTCOME = {
    "ok": ("32", "ok"),
    "conflict": ("33", "CONFLICT"),
    "fenced": ("1;31", "FENCED"),
    "info": ("90", "·"),
    "error": ("1;31", "ERROR"),
}

_BRIEFS = (
    ("Rotate the signing keys for the staging environment", "Generate, deploy, verify."),
    ("Migrate the report job to the new scheduler", "Keep the old job until parity is proven."),
    ("Add pagination to the audit log endpoint", "Cursor based; document the limits."),
    ("Fix the timezone bug in weekly digests", "Digests must use the recipient's timezone."),
    ("Speed up the cold start of the CLI", "Measure first; target under 200 ms."),
    ("Write a runbook for the cache warmer", "Include rollback steps."),
    ("Remove the deprecated v1 export format", "Announce in the changelog."),
    ("Add a health check to the ingest worker", "Expose /healthz and wire it to the probe."),
    ("Tighten input validation on uploads", "Reject files over the size limit early."),
    ("Backfill missing thumbnails", "Idempotent; safe to re-run."),
)
WAKE_MARGIN = 0.5  # the sleeper must wake at least this long after its lease ends


@dataclass
class ChaosConfig:
    url: str
    agents: int = 5
    tasks: int = 8
    ttl: float = 2.0
    pause: float = 5.0
    pace: float = 1.0
    seed: int = 42
    color: bool = False
    manager_token: str = field(default_factory=lambda: demo_token(DEMO_MANAGER))

    @property
    def lease_seconds(self) -> float:
        """The sleeper's real lease length (``ttl`` scaled by ``pace``)."""
        return self.ttl * self.pace

    @property
    def pause_seconds(self) -> float:
        return self.pause * self.pace

    def validate(self, min_ttl: float, max_ttl: float) -> None:
        """Raise ``ValueError`` if the scaled scenario cannot run against these server limits."""
        if cfg_bad := [n for n, v in (("ttl", self.ttl), ("pause", self.pause)) if v <= 0]:
            raise ValueError(f"{', '.join(cfg_bad)} must be positive")
        if self.pace <= 0:
            raise ValueError("pace must be positive")
        if self.agents < 4:
            raise ValueError("the chaos scenario needs at least 4 agents")
        if self.agents > len(CHAOS_WORKERS):
            raise ValueError(f"at most {len(CHAOS_WORKERS)} agents")
        if self.tasks < 2:
            raise ValueError("the chaos scenario needs at least 2 tasks")
        lease = self.lease_seconds
        if lease < min_ttl:
            raise ValueError(
                f"with --pace {self.pace:g} the sleeper's lease would be {lease:g}s, below the"
                f" server minimum of {min_ttl:g}s"
            )
        if lease * 4 > max_ttl:
            raise ValueError(
                f"with --pace {self.pace:g} worker leases would be {lease * 4:g}s, above the"
                f" server maximum of {max_ttl:g}s"
            )
        if self.pause_seconds < lease + WAKE_MARGIN:
            raise ValueError(
                f"the pause ({self.pause_seconds:g}s) must outlast the lease ({lease:g}s) by at"
                f" least {WAKE_MARGIN:g}s, or nothing goes stale"
            )


@dataclass
class ChaosResult:
    checks: list[Check]
    postconditions: list[Check]
    timeline: list[dict[str, Any]]
    counts: dict[str, int]
    task_ids: list[int]

    @property
    def fenced(self) -> int:
        return self.counts.get("fenced", 0)

    @property
    def outcome(self) -> Outcome:
        if not all_ok(self.checks):
            return "safety_violation"
        if not all_ok(self.postconditions):
            return "incomplete"
        return "ok"

    @property
    def ok(self) -> bool:
        return self.outcome == "ok"


class _Printer:
    def __init__(self, out: TextIO, color: bool) -> None:
        self.out = out
        self.color = color
        self.agents: dict[str, str] = {}

    def c(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def line(self, text: str = "") -> None:
        self.out.write(text + "\n")
        self.out.flush()

    def record(self, rec: dict[str, Any]) -> None:
        agent = safe_text(rec["agent"])
        if agent not in self.agents:
            self.agents[agent] = _PALETTE[len(self.agents) % len(_PALETTE)]
        code, label = _OUTCOME.get(str(rec["outcome"]), ("0", str(rec["outcome"])))
        task = f"#{rec['task']}" if rec.get("task") is not None else ""
        gen = f"gen {rec['generation']}" if rec.get("generation") is not None else ""
        self.line(
            f"{self.c('90', f'+{rec["t"]:6.2f}s')}  "
            f"{self.c(self.agents[agent], f'{agent:<8}')} "
            f"{safe_text(rec['action']):<13} {task:<6} {gen:<6} {self.c(code, f'{label:<8}')} "
            f"{self.c('90', safe_text(rec.get('detail') or ''))}"
        )

    def checks(self, title: str, checks: list[Check]) -> None:
        self.line(self.c("1", title))
        for check in checks:
            mark = self.c("32", "OK  ") if check.ok else self.c("1;31", "FAIL")
            self.line(f"  {mark} {check.name:<30} {safe_text(check.detail)}")
        self.line()


def _create_tasks(client: DispatchClient, cfg: ChaosConfig, run_label: str) -> list[int]:
    ids: list[int] = []
    for i in range(cfg.tasks):
        title, body = _BRIEFS[i % len(_BRIEFS)]
        task = client.create_task(
            f"{title} [{run_label}]",
            body,
            priority=1 if i < 2 else 0,
            labels=["sim", "chaos", run_label],
        )
        ids.append(int(task["id"]))
    return ids


def _data(event: dict[str, Any]) -> dict[str, Any]:
    data = event.get("data")
    return data if isinstance(data, dict) else {}


def _event_id(event: dict[str, Any]) -> int:
    value = event.get("id")
    return value if isinstance(value, int) and not isinstance(value, bool) else -1


def _when(value: Any) -> datetime | None:
    try:
        return from_iso(str(value)) if value is not None else None
    except ValueError:
        return None


def scenario_postconditions(
    *,
    timeline: list[dict[str, Any]],
    exits: dict[str, int | None],
    names: tuple[str, ...],
    sleeper_task: int,
    race_task: int,
    events: list[dict[str, Any]],
    final: dict[int, dict[str, Any]],
) -> list[Check]:
    """Did the experiment happen as designed? Each check names the exact step it needs."""
    sleeper, rescuer, racers = names[0], names[1], names[2:]
    checks: list[Check] = []

    def need(name: str, ok: bool, good: str, bad: str) -> None:
        checks.append(Check(name, ok, good if ok else bad))

    unclean = {n: code for n, code in exits.items() if code != 0}
    missing = [n for n in names if n not in exits]
    need(
        "agents_exited_cleanly",
        not unclean and not missing,
        f"{len(names)} agent processes exited with status 0",
        f"exit codes {unclean}, no exit report from {missing}",
    )
    errors = [r for r in timeline if r["outcome"] == "error"]
    need(
        "no_agent_errors",
        not errors,
        "no agent recorded an error",
        "; ".join(f"{r['agent']}: {r['detail']}" for r in errors[:3]),
    )

    first_claims: dict[str, dict[str, Any]] = {}
    for r in timeline:
        if r["agent"] in racers and r["action"] == "claim" and r["task"] == race_task:
            first_claims.setdefault(str(r["agent"]), r)
    winners = [a for a, r in first_claims.items() if r["outcome"] == "ok"]
    losers_ok = all(
        r["outcome"] == "conflict" and r["reason"] == "held_by_other"
        for a, r in first_claims.items()
        if a not in winners
    )
    need(
        "race_has_one_winner",
        len(first_claims) == len(racers) and len(winners) == 1 and losers_ok,
        f"#{race_task}: {winners[0] if winners else '?'} won, {len(racers) - 1} rejected"
        " (held_by_other)",
        f"#{race_task}: {len(first_claims)} racing claims, winners {winners}",
    )

    def step(agent: str, op: str, task: int) -> list[dict[str, Any]]:
        return [r for r in timeline if r["agent"] == agent and r["op"] == op and r["task"] == task]

    takeover = [r for r in step(rescuer, "claim", sleeper_task) if r["outcome"] == "ok"]
    finished = [r for r in step(rescuer, "status:done", sleeper_task) if r["outcome"] == "ok"]

    # -- the expiry itself, from the server's log: the sleeper's grant, its one expiry at the
    # grant's deadline and the expiry transition, then the rescue and its completion after it
    task_events = sorted((e for e in events if e.get("task_id") == sleeper_task), key=_event_id)
    grants = [
        e
        for e in task_events
        if e.get("type") == "claimed"
        and e.get("actor") == sleeper
        and _data(e).get("generation") == 1
    ]
    expiries = [
        e
        for e in task_events
        if e.get("type") == "lease_expired"
        and _data(e).get("holder") == sleeper
        and _data(e).get("generation") == 1
    ]
    voluntary = [
        e
        for e in task_events
        if e.get("type") == "released"
        and e.get("actor") == sleeper
        and _data(e).get("reason") == "released"
    ]
    expiry_ok, expiry_detail = False, "no expiry of the sleeper's generation 1 in the server log"
    rescue: dict[str, Any] | None = None
    if len(grants) == 1 and len(expiries) == 1 and not voluntary:
        grant, expiry = grants[0], expiries[0]
        deadline = _when(_data(grant).get("expires_at"))
        recorded = _when(_data(expiry).get("expired_at"))
        observed = _when(expiry.get("ts"))
        after = [e for e in task_events if _event_id(e) > _event_id(expiry)]
        transition = after[0] if after else {}
        expiry_ok = (
            deadline is not None
            and recorded == deadline
            and observed is not None
            and observed >= deadline
            and expiry.get("actor") == "system"
            and transition.get("type") == "status"
            and _data(transition).get("cause") == "lease_expired"
            and _data(transition).get("from") == "running"
            and _data(transition).get("to") in {"queued", "blocked"}
            and _data(transition).get("generation") == 1
        )
        expiry_detail = (
            f"expiry at {_data(expiry).get('expired_at')} (grant deadline"
            f" {_data(grant).get('expires_at')}), observed {expiry.get('ts')}, transition"
            f" {_data(transition).get('from')} -> {_data(transition).get('to')}"
        )
        rescue = next(
            (
                e
                for e in after
                if e.get("type") == "claimed"
                and e.get("actor") == rescuer
                and _data(e).get("generation") == 2
            ),
            None,
        )
    elif voluntary:
        expiry_detail = f"{sleeper} released its lease itself: nothing expired"
    need(
        "sleeper_lease_expired",
        expiry_ok,
        f"{sleeper}'s generation 1 on #{sleeper_task} expired exactly at its deadline and the"
        " task left running (server log)",
        expiry_detail,
    )
    server_done = rescue is not None and any(
        e.get("type") == "status"
        and e.get("actor") == rescuer
        and _data(e).get("to") == "done"
        and _data(e).get("cause") == "report"
        and _data(e).get("generation") == 2
        and _event_id(e) > _event_id(rescue)
        for e in task_events
    )
    need(
        "rescuer_took_over_and_finished",
        len(takeover) == 1
        and takeover[0]["generation"] == 2
        and len(finished) == 1
        and finished[0]["generation"] == 2
        and server_done,
        f"{rescuer} claimed #{sleeper_task} as generation 2 after the expiry and completed it",
        f"{rescuer} on #{sleeper_task}: claims {takeover}, completions {finished}, rescue in the"
        f" log after the expiry: {rescue is not None}, completion in the log: {server_done}",
    )

    fenced_steps = []
    for label, op in (("progress", "progress"), ("done", "status:done")):
        tries = [r for r in step(sleeper, op, sleeper_task) if r["generation"] == 1]
        last = tries[-1] if tries else None
        server = [
            e
            for e in events
            if e["type"] == "fence_rejected"
            and e["task_id"] == sleeper_task
            and e["actor"] == sleeper
            and e["data"].get("op") == op
            and e["data"].get("presented_generation") == 1
            and e["data"].get("reason") == "stale_generation"
        ]
        if (
            last is not None
            and last["outcome"] == "fenced"
            and last["reason"] == "stale_generation"
            and len(server) == 1
        ):
            fenced_steps.append(label)
    need(
        "sleeper_stale_writes_fenced",
        fenced_steps == ["progress", "done"],
        f"{sleeper}'s stale progress and done on #{sleeper_task} (generation 1) were both"
        " rejected with stale_generation, and the log records both",
        f"only {fenced_steps} of {sleeper}'s stale writes were fenced as expected",
    )

    not_done = {t: s["status"] for t, s in final.items() if s["status"] != "done"}
    sleeper_final = final.get(sleeper_task, {})
    need(
        "expected_final_states",
        not not_done
        and sleeper_final.get("generation") == 2
        and sleeper_final.get("generation_holder") == rescuer,
        f"all {len(final)} tasks done; #{sleeper_task} finished by {rescuer} at generation 2",
        f"not done: {not_done}; #{sleeper_task} generation {sleeper_final.get('generation')}"
        f" holder {sleeper_final.get('generation_holder')}",
    )
    return checks


def run_chaos(cfg: ChaosConfig, out: TextIO = sys.stdout) -> ChaosResult:
    printer = _Printer(out, cfg.color)
    run_label = f"run-{secrets.token_hex(3)}"
    manager = DispatchClient(cfg.url, cfg.manager_token)
    try:
        limits = manager.config()
        cfg.validate(float(limits["min_ttl"]), float(limits["max_ttl"]))
        task_ids = _create_tasks(manager, cfg, run_label)
        sleeper_task, race_task = task_ids[0], task_ids[1]
        names = CHAOS_WORKERS[: cfg.agents]
        printer.line(
            printer.c("1", "chaos scenario")
            + f"  run {run_label}: {cfg.agents} agent processes, {cfg.tasks} tasks,"
            f" lease ttl {cfg.lease_seconds:g}s, pause {cfg.pause_seconds:g}s"
        )
        printer.line(
            f"  {names[0]} will pause past its lease on #{sleeper_task};"
            f" {names[1]} will take it over; the rest race for #{race_task}"
        )
        printer.line()

        ctx = mp.get_context("spawn")
        events: Any = ctx.Queue()
        barrier = ctx.Barrier(len(names) - 2)
        t0 = time.time()
        procs = []
        for index, name in enumerate(names):
            role = "sleeper" if index == 0 else "rescuer" if index == 1 else "worker"
            spec = AgentSpec(
                name=name,
                token=demo_token(name),
                role=role,
                url=cfg.url,
                run_label=run_label,
                sleeper_task=sleeper_task,
                race_task=race_task,
                ttl=cfg.lease_seconds,
                pause=cfg.pause_seconds,
                pace=cfg.pace,
                seed=cfg.seed,
            )
            proc = ctx.Process(
                target=run_agent,
                args=(spec, events, barrier if role == "worker" else None, t0),
                name=f"agent-{name}",
            )
            proc.start()
            procs.append((name, proc))

        timeline: list[dict[str, Any]] = []
        reported: set[str] = set()
        deadline = time.time() + 120 * cfg.pace + cfg.pause_seconds * 4

        def take(rec: dict[str, Any]) -> None:
            if rec.get("exit"):
                reported.add(str(rec["agent"]))
            else:
                timeline.append(rec)
                printer.record(rec)

        while len(reported) < len(procs) and time.time() < deadline:
            try:
                take(events.get(timeout=0.5))
            except queue_mod.Empty:
                if not any(p.is_alive() for _, p in procs):
                    break
        for _, proc in procs:
            proc.join(timeout=10)
            if proc.is_alive():  # pragma: no cover - only on a hung agent
                proc.terminate()
                proc.join(timeout=5)
        while True:  # drain late records
            try:
                take(events.get_nowait())
            except queue_mod.Empty:
                break
        exits = {name: proc.exitcode for name, proc in procs if name in reported}

        # -- verify from the server's own event log and task snapshots ----------------------
        server_events: list[dict[str, Any]] = []
        snapshots: dict[int, dict[str, Any]] = {}
        for task_id in task_ids:
            server_events.extend(dict(e) for e in manager.iter_events(task_id))
            snapshots[task_id] = dict(manager.get_task(task_id, events_limit=1))
        rejections = [
            {
                "task_id": r["task"],
                "agent": r["agent"],
                "presented_generation": r.get("presented_generation"),
            }
            for r in timeline
            if r["outcome"] == "fenced"
        ]
        checks = check_invariants(
            server_events,
            client_rejections=rejections,
            managers=[DEMO_MANAGER],
            snapshots=snapshots,
        )
        post = scenario_postconditions(
            timeline=timeline,
            exits=exits,
            names=names,
            sleeper_task=sleeper_task,
            race_task=race_task,
            events=server_events,
            final=snapshots,
        )
        counts = Counter(str(r["outcome"]) for r in timeline)
        server_counts = Counter(str(e["type"]) for e in server_events)
        final = Counter(str(s["status"]) for s in snapshots.values())
    finally:
        manager.close()

    result = ChaosResult(
        checks=checks,
        postconditions=post,
        timeline=timeline,
        counts=dict(counts),
        task_ids=task_ids,
    )
    printer.line()
    printer.line(printer.c("1", "server event log"))
    printer.line(
        "  "
        + ", ".join(
            f"{k}={server_counts.get(k, 0)}"
            for k in ("claimed", "claim_rejected", "lease_expired", "fence_rejected", "status")
        )
        + "   final: "
        + ", ".join(f"{k}={v}" for k, v in sorted(final.items()))
    )
    printer.line()
    printer.checks("safety invariants (strict replay of the server log)", checks)
    printer.checks("scenario postconditions", post)
    verdict = {
        "ok": printer.c("1;32", f"all invariants hold; {result.fenced} stale write(s) fenced"),
        "safety_violation": printer.c("1;31", "SAFETY VIOLATION"),
        "incomplete": printer.c(
            "1;33", "INCOMPLETE EXPERIMENT: safety held but the scenario did not run as designed"
        ),
    }[result.outcome]
    printer.line(verdict)
    return result


# ----------------------------------------------------------------------------------------
# optional private server


def _reachable(url: str) -> bool:
    try:
        return httpx.get(url.rstrip("/") + "/healthz", timeout=1.0).status_code == 200
    except httpx.HTTPError:
        return False


@contextmanager
def private_server(
    url: str, out: TextIO = sys.stderr, *, extra_args: tuple[str, ...] = ()
) -> Iterator[str]:
    """Start a throwaway server (demo tokens, temp database) on the host/port of ``url``."""
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError(f"refusing to start a private server on non-loopback host {host}")
    port = parsed.port or 80
    with tempfile.TemporaryDirectory(prefix="dispatch-sim-", ignore_cleanup_errors=True) as tmp:
        db = Path(tmp) / "sim.db"
        log = (Path(tmp) / "server.log").open("w", encoding="utf-8")
        env = dict(os.environ, DISPATCH_LOG_LEVEL="WARNING")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "dispatchboard",
                "serve",
                "--db",
                str(db),
                "--host",
                host,
                "--port",
                str(port),
                "--demo-tokens",
                "--reaper-interval",
                "0.25",
                "--quiet",
                *extra_args,
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            deadline = time.time() + 30
            while not _reachable(url):
                if proc.poll() is not None or time.time() > deadline:
                    log.close()
                    text = (Path(tmp) / "server.log").read_text(encoding="utf-8")
                    raise RuntimeError(f"private server failed to start:\n{text[-2000:]}")
                time.sleep(0.2)
            out.write(f"started a private server at {url} (temporary database)\n")
            yield url
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover
                proc.kill()
                proc.wait()
            log.close()


def ensure_server(url: str, spawn: bool) -> Any:
    if _reachable(url):
        return _Existing(url)
    if not spawn:
        raise RuntimeError(f"no dispatch server answers at {url}")
    return private_server(url)


class _Existing:
    def __init__(self, url: str) -> None:
        self.url = url

    def __enter__(self) -> str:
        return self.url

    def __exit__(self, *exc: object) -> None:
        return None
