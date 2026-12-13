"""Controlled failure comparison: the same paused-worker script with and without fencing.

Each trial runs in-process on a private in-memory database with a fake clock, so both modes see
exactly the same sequence of operations at exactly the same (simulated) times:

1. worker ``a`` claims the task (lease 30 s) and reports progress, then freezes;
2. its lease expires, the reaper requeues the task, worker ``b`` claims it (generation 2),
   works, attaches its result and reports done;
3. ``a`` wakes up after ``b``'s claim (sometimes before ``b`` finishes, sometimes after) and
   reports progress, attaches its own result and reports done, all with generation 1.

Every trial validates that the script itself ran as designed (``a`` and ``b`` got generations
1 and 2, the reaper requeued the task, ``b``'s writes were accepted unless ``a``'s stale
completion had already finished the task) and only accepts the rejections each mode can produce
(fenced writes with fencing, an invalid ``done -> done`` without). Anything else raises
:class:`HarnessError` instead of being counted.

"Fencing off" is :class:`_UnfencedService`, a subclass used only here: it skips the generation
and revision checks. It cannot be selected through the API, the settings or any CLI flag of the
board; ``dispatch simulate --compare`` only ever runs it against its own throwaway database.
"""

from __future__ import annotations

import random
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TextIO

from ..clock import FakeClock
from ..errors import DomainError, FenceRejected, InvalidTransition
from ..models import Actor, EventType, Role, TaskStatus
from ..service import DispatchService
from ..storage.sqlite import SqliteRepository

MANAGER = Actor("planner", Role.MANAGER)
SLEEPER = Actor("a", Role.WORKER)
RESCUER = Actor("b", Role.WORKER)
TTL = 30.0
STALE_STEPS = ("a:progress90", "a:artifact", "a:done")


class _UnfencedService(DispatchService):
    """The baseline: a TTL lease decides who may claim, but writes are never fenced."""

    _fencing_enabled = False


class HarnessError(RuntimeError):
    """A trial did not run as scripted: its numbers would mean nothing."""


@dataclass(frozen=True)
class Trial:
    stale_progress_accepted: bool
    stale_artifact_accepted: bool
    stale_terminal_accepted: bool
    corrupted_final_result: bool  # final status, result artifact or progress is not b's
    wrong_completing_actor: bool  # the completion the task rests on was not reported by b
    recovery_seconds: float | None  # None: the final state stayed wrong

    @property
    def stale_writes_accepted(self) -> int:
        return (
            self.stale_progress_accepted
            + self.stale_artifact_accepted
            + self.stale_terminal_accepted
        )


@dataclass(frozen=True)
class ModeSummary:
    mode: str
    trials: list[Trial]

    def count(self, name: str) -> int:
        return sum(bool(getattr(t, name)) for t in self.trials)

    @property
    def stale_writes_accepted(self) -> int:
        return sum(t.stale_writes_accepted for t in self.trials)

    @property
    def recovered(self) -> list[float]:
        return [t.recovery_seconds for t in self.trials if t.recovery_seconds is not None]

    def recovery_text(self) -> str:
        times = self.recovered
        never = len(self.trials) - len(times)
        if not times:
            return f"never ({never} of {len(self.trials)} stay wrong)"
        text = f"{statistics.median(times):.0f} s median"
        return text + (f", never in {never}" if never else "")


COLUMNS = (
    ("stale_progress_accepted", "Stale progress accepted"),
    ("stale_artifact_accepted", "Stale results accepted"),
    ("stale_terminal_accepted", "Stale done accepted"),
    ("corrupted_final_result", "Corrupted final result"),
    ("wrong_completing_actor", "Wrong completing worker"),
)


@dataclass(frozen=True)
class Comparison:
    fenced: ModeSummary
    unfenced: ModeSummary

    @property
    def fencing_protected(self) -> bool:
        return all(self.fenced.count(name) == 0 for name, _ in COLUMNS)

    def rows(self) -> list[tuple[str, ...]]:
        return [
            (
                s.mode,
                str(len(s.trials)),
                *(str(s.count(name)) for name, _ in COLUMNS),
                s.recovery_text(),
            )
            for s in (self.fenced, self.unfenced)
        ]

    def markdown(self) -> str:
        header = ["Mode", "Trials", *(label for _, label in COLUMNS), "Time to recovery"]
        lines = [
            "| " + " | ".join(header) + " |",
            "|---|" + "---:|" * (len(header) - 2) + "---|",
        ]
        lines += ["| " + " | ".join(r) + " |" for r in self.rows()]
        return "\n".join(lines)


def run_trial(*, fencing: bool, rng: random.Random) -> Trial:
    clock = FakeClock()
    start = clock.now()
    repo = SqliteRepository(":memory:")
    try:
        cls = DispatchService if fencing else _UnfencedService
        svc = cls(repo, clock, default_ttl=TTL, min_ttl=1, max_ttl=3600)
        task_id = svc.create_task(MANAGER, "Apply the schema migration", "Run it once.").id
        b_claims = TTL + rng.uniform(1, 10)
        b_works = rng.uniform(20, 90)
        a_wakes = b_claims + rng.uniform(1, 120)
        outcome: dict[str, str] = {}
        gens: dict[str, int] = {}
        # The rejections each mode can legitimately produce; anything else is a harness bug.
        expected_rejections: tuple[type[DomainError], ...] = (
            (FenceRejected,) if fencing else (InvalidTransition,)
        )

        def attempt(label: str, fn: Callable[[], object]) -> None:
            try:
                fn()
                outcome[label] = "ok"
            except expected_rejections as exc:
                outcome[label] = type(exc).__name__

        def a_claim() -> None:
            gens["a"] = svc.claim(SLEEPER, task_id, ttl_seconds=TTL).generation

        def b_claim() -> None:
            gens["b"] = svc.claim(RESCUER, task_id, ttl_seconds=TTL * 4).generation

        def reap() -> None:
            if svc.reap_expired() != [task_id]:
                raise HarnessError("the reaper did not expire the sleeper's lease")

        script: list[tuple[float, str, Callable[[], object]]] = [
            (0.0, "a:claim", a_claim),
            (
                1.0,
                "a:progress",
                lambda: svc.report_progress(SLEEPER, task_id, gens["a"], percent=20),
            ),
            (TTL + 0.5, "reaper", reap),
            (b_claims, "b:claim", b_claim),
            (
                b_claims + b_works / 2,
                "b:progress",
                lambda: svc.report_progress(RESCUER, task_id, gens["b"], percent=50),
            ),
            (
                b_claims + b_works,
                "b:artifact",
                lambda: svc.add_artifact(
                    RESCUER, task_id, gens["b"], name="result", uri="artifact://result-from-b"
                ),
            ),
            (
                b_claims + b_works,
                "b:done",
                lambda: svc.report_status(RESCUER, task_id, gens["b"], TaskStatus.DONE, revision=1),
            ),
            (a_wakes, "a:progress90", lambda: svc.report_progress(SLEEPER, task_id, 1, percent=90)),
            (
                a_wakes,
                "a:artifact",
                lambda: svc.add_artifact(
                    SLEEPER, task_id, 1, name="result", uri="artifact://result-from-a"
                ),
            ),
            (
                a_wakes,
                "a:done",
                lambda: svc.report_status(SLEEPER, task_id, 1, TaskStatus.DONE, revision=1),
            ),
        ]
        for when, label, fn in sorted(script, key=lambda s: s[0]):
            clock.set(start + timedelta(seconds=when))
            attempt(label, fn)

        _validate(outcome, gens, fencing=fencing, a_first=a_wakes < b_claims + b_works)
        events = svc.get_events(task_id)
        results = [e for e in events if e.type is EventType.ARTIFACT and e.data["name"] == "result"]
        task = svc.get_task(task_id)
        completion = next((e for e in events if e.id == task.completion_event_id), None)
        wrong_actor = completion is None or completion.actor != RESCUER.name
        corrupted = (
            task.status is not TaskStatus.DONE
            or not results
            or results[-1].actor != RESCUER.name
            or task.progress != 100
        )
        recovery = None
        if not corrupted and not wrong_actor and completion is not None:
            recovery = (completion.ts - (start + timedelta(seconds=TTL))).total_seconds()
        return Trial(
            stale_progress_accepted=outcome["a:progress90"] == "ok",
            stale_artifact_accepted=outcome["a:artifact"] == "ok",
            stale_terminal_accepted=outcome["a:done"] == "ok",
            corrupted_final_result=corrupted,
            wrong_completing_actor=wrong_actor,
            recovery_seconds=recovery,
        )
    finally:
        repo.close()


def _validate(
    outcome: dict[str, str], gens: dict[str, int], *, fencing: bool, a_first: bool
) -> None:
    """The claimant's and the rescuer's steps must have gone exactly as scripted."""
    problems = []
    if gens.get("a") != 1 or gens.get("b") != 2:
        problems.append(f"generations {gens} instead of a=1, b=2")
    for label in ("a:claim", "a:progress", "reaper", "b:claim", "b:progress", "b:artifact"):
        if outcome.get(label) != "ok":
            problems.append(f"{label} was {outcome.get(label)}")
    # Without fencing the sleeper's stale done can finish the task before b does.
    rescuer_done = {"ok"} if fencing or not a_first else {"InvalidTransition"}
    if outcome.get("b:done") not in rescuer_done:
        problems.append(f"b:done was {outcome.get('b:done')}")
    for label in STALE_STEPS:
        allowed = {"FenceRejected"} if fencing else {"ok", "InvalidTransition"}
        if outcome.get(label) not in allowed:
            problems.append(f"{label} was {outcome.get(label)}")
    if problems:
        raise HarnessError("trial did not run as scripted: " + "; ".join(problems))


def run_comparison(*, trials: int = 40, seed: int = 42) -> Comparison:
    if trials < 1:
        raise ValueError("trials must be at least 1")
    summaries = []
    for fencing, mode in ((True, "fencing on"), (False, "fencing off")):
        rng = random.Random(seed)  # identical schedules in both modes
        summaries.append(
            ModeSummary(mode, [run_trial(fencing=fencing, rng=rng) for _ in range(trials)])
        )
    return Comparison(summaries[0], summaries[1])


def print_comparison(comparison: Comparison, out: TextIO, *, color: bool = False) -> None:
    def c(code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if color else text

    out.write(c("1", "paused-worker scenario, same script with and without fencing") + "\n")
    out.write(
        f"  each trial: a claims (lease {TTL:g}s) and freezes; b takes over and finishes;"
        " a wakes and writes progress, its result and done with its old generation\n\n"
    )
    header = (
        "mode",
        "trials",
        "stale progress",
        "stale result",
        "stale done",
        "corrupted result",
        "wrong finisher",
        "recovery",
    )
    rows = [header, *comparison.rows()]
    widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
    for i, row in enumerate(rows):
        line = "  ".join(cell.ljust(widths[j]) for j, cell in enumerate(row))
        out.write(("  " + c("1", line) if i == 0 else "  " + line) + "\n")
    out.write(
        "\n  stale = writes the paused worker made with its old generation that the board"
        " accepted;\n  corrupted result = the final status, result artifact or progress is not"
        " the rescuer's;\n  wrong finisher = the completion the task rests on was reported by the"
        " paused worker\n\n"
    )
    verdict = (
        c("1;32", "fencing rejected every stale write")
        if comparison.fencing_protected
        else c("1;31", "FENCING DID NOT PROTECT THE TASK")
    )
    out.write(verdict + "\n")
