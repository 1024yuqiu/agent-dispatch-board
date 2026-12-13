"""Fake agents for the failure simulator. Each one runs in its own OS process.

Durations in an :class:`AgentSpec` are already scaled by the scenario's pace: ``ttl`` and
``pause`` are the real seconds sent to the server and slept, ``pace`` only scales the small
think-time jitter between calls.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from multiprocessing.synchronize import Barrier
from typing import Any, Protocol

from ..client import ConflictError, DispatchClient


class _Queue(Protocol):
    def put(self, obj: Any) -> None: ...


@dataclass(frozen=True)
class AgentSpec:
    name: str
    token: str
    role: str  # "sleeper" | "rescuer" | "worker"
    url: str
    run_label: str
    sleeper_task: int
    race_task: int
    ttl: float  # lease seconds of the sleeper's claim (workers use 4x)
    pause: float  # seconds the sleeper is frozen
    pace: float
    seed: int


class _Agent:
    def __init__(self, spec: AgentSpec, queue: _Queue, t0: float) -> None:
        self.spec = spec
        self.queue = queue
        self.t0 = t0
        self.rng = random.Random(f"{spec.seed}:{spec.name}")
        self.client = DispatchClient(spec.url, spec.token, timeout=15, retries=0)

    def emit(
        self,
        action: str,
        task: int | None = None,
        *,
        op: str | None = None,
        generation: int | None = None,
        outcome: str = "ok",
        detail: str = "",
        reason: str | None = None,
        presented_generation: int | None = None,
    ) -> None:
        self.queue.put(
            {
                "t": time.time() - self.t0,
                "agent": self.spec.name,
                "role": self.spec.role,
                "action": action,
                "op": op or action,
                "task": task,
                "generation": generation,
                "outcome": outcome,
                "reason": reason,
                "detail": detail,
                "presented_generation": presented_generation,
            }
        )

    def think(self, seconds: float) -> None:
        time.sleep(seconds * self.spec.pace)

    def try_write(self, action: str, op: str, task: int, generation: int, fn: Any) -> bool:
        try:
            fn()
        except ConflictError as exc:
            outcome = "fenced" if exc.fenced else "conflict"
            self.emit(
                action,
                task,
                op=op,
                generation=generation,
                outcome=outcome,
                reason=exc.reason,
                detail=str(exc.problem.get("detail", "")),
                presented_generation=generation,
            )
            return False
        self.emit(action, task, op=op, generation=generation)
        return True

    def claim(self, task: int, ttl: float) -> tuple[int, int] | None:
        """Claim ``task``; returns ``(generation, revision)`` or ``None`` if rejected."""
        try:
            result = self.client.claim(task, ttl_seconds=ttl)
        except ConflictError as exc:
            holder = exc.problem.get("holder")
            self.emit(
                "claim",
                task,
                outcome="conflict",
                reason=exc.reason,
                detail=f"rejected: {exc.reason}" + (f" (held by {holder})" if holder else ""),
            )
            return None
        generation = int(result["generation"])
        self.emit("claim", task, generation=generation, detail=f"lease {ttl:g}s")
        return generation, int(result["revision"])

    def work(self, task: int, generation: int, revision: int) -> None:
        self.think(self.rng.uniform(0.2, 0.5))
        if not self.try_write(
            "progress 50%",
            "progress",
            task,
            generation,
            lambda: self.client.progress(task, generation, percent=50, message="halfway"),
        ):
            return
        self.think(self.rng.uniform(0.2, 0.5))
        if not self.try_write(
            "renew",
            "renew",
            task,
            generation,
            lambda: self.client.renew(task, generation, ttl_seconds=self.spec.ttl * 4),
        ):
            return
        self.think(self.rng.uniform(0.2, 0.5))
        self.try_write(
            "done",
            "status:done",
            task,
            generation,
            lambda: self.client.complete(
                task, generation, message="all checks green", revision=revision
            ),
        )

    def queued_tasks(self) -> list[int]:
        page = self.client.list_tasks(
            status="queued", label=self.spec.run_label, order="queue", limit=50
        )
        return [int(t["id"]) for t in page["items"] if int(t["id"]) != self.spec.sleeper_task]

    def work_loop(self) -> None:
        idle_rounds = 0
        while idle_rounds < 3:
            ids = self.queued_tasks()
            if not ids:
                idle_rounds += 1
                self.think(0.3)
                continue
            idle_rounds = 0
            task = self.rng.choice(ids[:3])
            grant = self.claim(task, self.spec.ttl * 4)
            if grant is not None:
                self.work(task, *grant)
            else:
                self.think(self.rng.uniform(0.05, 0.2))

    # -- roles -------------------------------------------------------------------------------

    def run_sleeper(self) -> None:
        task = self.spec.sleeper_task
        grant = self.claim(task, self.spec.ttl)
        if grant is None:
            return
        generation, revision = grant
        self.try_write(
            "progress 30%",
            "progress",
            task,
            generation,
            lambda: self.client.progress(task, generation, percent=30, message="started"),
        )
        self.emit(
            "pause",
            task,
            generation=generation,
            outcome="info",
            detail=f"stop-the-world pause for {self.spec.pause:.1f}s"
            f" (lease is {self.spec.ttl:.1f}s, no renewals)",
        )
        time.sleep(self.spec.pause)
        self.emit(
            "wake",
            task,
            generation=generation,
            outcome="info",
            detail="resumes and still believes it owns the task",
        )
        self.try_write(
            "progress 90%",
            "progress",
            task,
            generation,
            lambda: self.client.progress(task, generation, percent=90, message="almost there"),
        )
        self.try_write(
            "done",
            "status:done",
            task,
            generation,
            lambda: self.client.complete(
                task, generation, message="finished (stale!)", revision=revision
            ),
        )

    def run_rescuer(self) -> None:
        task = self.spec.sleeper_task
        deadline = time.time() + 60 * self.spec.pace + self.spec.pause * 4
        announced = False
        while time.time() < deadline:
            detail = self.client.get_task(task, events_limit=1)
            lease = detail["lease"]
            if int(detail["generation"]) >= 1 and (lease is None or not lease["live"]):
                break
            if not announced and lease:
                self.emit(
                    "watch",
                    task,
                    outcome="info",
                    detail=f"waiting for {lease['owner']}'s lease to lapse",
                )
                announced = True
            time.sleep(0.1)
        grant = self.claim(task, self.spec.ttl * 4)
        if grant is not None:
            self.emit(
                "takeover",
                task,
                generation=grant[0],
                outcome="info",
                detail="expired lease observed; new fencing token issued",
            )
            self.work(task, *grant)
        self.work_loop()

    def run_worker(self, barrier: Barrier | None) -> None:
        if barrier is not None:
            barrier.wait(timeout=30)
        grant = self.claim(self.spec.race_task, self.spec.ttl * 4)
        if grant is not None:
            self.work(self.spec.race_task, *grant)
        self.work_loop()


def run_agent(spec: AgentSpec, queue: _Queue, barrier: Barrier | None, t0: float) -> None:
    """Process entry point. Any exception is reported as an ``error`` record."""
    agent = _Agent(spec, queue, t0)
    try:
        if spec.role == "sleeper":
            agent.run_sleeper()
        elif spec.role == "rescuer":
            agent.run_rescuer()
        else:
            agent.run_worker(barrier)
    except Exception as exc:  # pragma: no cover - surfaced as a failed postcondition
        agent.emit("error", outcome="error", detail=repr(exc))
    finally:
        agent.client.close()
        queue.put({"agent": spec.name, "exit": True})
