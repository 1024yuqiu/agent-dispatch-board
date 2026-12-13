"""Write the legacy database fixtures with the release that wrote such databases.

The SQL dumps next to this file are real databases of earlier releases, written by that release's
own code (not reconstructed by hand), so the upgrade tests read exactly what those releases wrote.
Regenerate them from a checkout of each release, with that checkout's ``src`` first on the path:

    git worktree add /tmp/r1 031703b   # first release (schema 1)
    git worktree add /tmp/r2 f63269a   # second release (schema 3)
    git worktree add /tmp/r3 5ea0308   # third release (schema 6)
    PYTHONPATH=/tmp/r1/src python make_fixtures.py make v1.sql
    PYTHONPATH=/tmp/r2/src python make_fixtures.py make v3.sql
    PYTHONPATH=/tmp/r3/src python make_fixtures.py upgrade v1.sql v3-edited.sql --target 3
    PYTHONPATH=/tmp/r3/src python make_fixtures.py upgrade v3.sql v6.sql --target 6 --more
    PYTHONPATH=/tmp/r3/src python make_fixtures.py upgrade v1.sql v6-reviews.sql --target 6 --review

``v3-edited`` is a first-release database brought to schema 3 by the third release, whose copy of
migration 0003 had been edited; ``v6`` is the second-release database upgraded by the third
release, with a few tasks the third release wrote afterwards. ``v6-reviews`` is the first-release
database upgraded by the third release, followed by two verdicts only that release recorded this
way: a keyed review (its stored outcome predates the attribution field) and an acceptance by a
trusted check with another name than the task requires.
"""

from __future__ import annotations

import argparse
import inspect
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from dispatchboard.clock import FakeClock
from dispatchboard.models import Actor, Role, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.storage.sqlite import SqliteRepository

MANAGER = Actor("planner", Role.MANAGER)
A = Actor("worker-a", Role.WORKER)
B = Actor("worker-b", Role.WORKER)
SHA = "c" * 64


def _params(fn: Any) -> set[str]:
    return set(inspect.signature(fn).parameters)


class Era:
    """Calls the service of whichever release is importable, in that release's own way."""

    def __init__(self, service: DispatchService, clock: FakeClock) -> None:
        self.s = service
        self.clock = clock
        revise = _params(service.revise_task)
        self.v1 = "expected_revision" not in revise
        self.v6 = "expected_completion" in revise

    def tick(self) -> None:
        self.clock.advance(7)

    def create(self, title: str, acceptance: str | None = None) -> int:
        self.tick()
        if acceptance is None:
            return self.s.create_task(MANAGER, title, "v1").id
        return self.s.create_task(MANAGER, title, "v1", acceptance=acceptance).id  # type: ignore[call-arg]

    def claim(self, who: Actor, task_id: int) -> int:
        self.tick()
        return self.s.claim(who, task_id, ttl_seconds=3600).generation

    def revise(self, task_id: int, body: str, *, reopen: bool = False) -> None:
        self.tick()
        task = self.s.get_task(task_id)
        kwargs: dict[str, Any] = {"reopen": reopen}
        if not self.v1:
            kwargs["expected_revision"] = task.revision
        if self.v6 and reopen:
            kwargs["expected_completion"] = task.completion_event_id
        self.s.revise_task(MANAGER, task_id, task.title, body, **kwargs)

    def done(self, who: Actor, task_id: int, gen: int) -> None:
        self.tick()
        task = self.s.get_task(task_id)
        if self.v1:
            self.s.report_status(who, task_id, gen, TaskStatus.DONE)
        else:
            self.s.report_status(who, task_id, gen, TaskStatus.DONE, revision=task.revision)  # type: ignore[call-arg]

    def ack(self, who: Actor, task_id: int, gen: int) -> int:
        self.tick()
        task = self.s.get_task(task_id)
        return self.s.acknowledge(who, task_id, gen, task.revision).generation  # type: ignore[attr-defined, no-any-return]

    def accept(self, task_id: int) -> None:
        self.tick()
        task = self.s.get_task(task_id)
        kwargs: dict[str, Any] = {"reason": "looks right"}
        if self.v6:
            kwargs["expected_completion"] = task.completion_event_id
        self.s.review(MANAGER, task_id, "accepted", **kwargs)  # type: ignore[attr-defined]


def scenario(era: Era) -> None:
    """The tasks every release can write, plus what only the second release allowed."""
    # plain: claimed and done
    t = era.create("plain done")
    era.done(A, t, era.claim(A, t))
    # the brief changed under a live grant, then the task was completed
    t = era.create("done after a revision under the grant")
    gen = era.claim(A, t)
    era.revise(t, "v2")
    if not era.v1:
        gen = era.ack(A, t, gen)
    era.done(A, t, gen)
    # completed, then reopened: the grant was revoked
    t = era.create("reopened")
    era.done(A, t, era.claim(A, t))
    era.revise(t, "v2", reopen=True)
    # a live grant on revision 1 while the brief is at revision 2
    t = era.create("live grant, newer brief")
    era.claim(B, t)
    era.revise(t, "v2")
    # still running
    t = era.create("running")
    gen = era.claim(B, t)
    era.tick()
    era.s.report_progress(B, t, gen, percent=50)
    if era.v1 or era.v6:  # the rest only the second release allowed (or wrote this way)
        return
    # second release only: a finished task's brief could change without a reopen, and the old
    # task-level verdict stayed (the drift sequence)
    t = era.create("drift", acceptance="review")
    era.done(A, t, era.claim(A, t))
    era.revise(t, "v2")
    era.accept(t)
    # second release only: an automatic checker (evidence presence) accepted it
    t = era.create("checker", acceptance="checker:artifact-sha256")
    gen = era.claim(A, t)
    era.tick()
    era.s.add_artifact(A, t, gen, name="result", uri="artifact://result", sha256=SHA)
    era.done(A, t, gen)
    era.tick()
    era.s.run_acceptance_check(MANAGER, t)  # type: ignore[attr-defined]
    # second release: a manager review
    t = era.create("reviewed", acceptance="review")
    era.done(A, t, era.claim(A, t))
    era.accept(t)


def more(era: Era) -> None:
    """Tasks the third release wrote after its upgrade (current event schema)."""
    t = era.create("third release: reviewed", acceptance="review")
    era.done(A, t, era.claim(A, t))
    era.accept(t)
    t = era.create("third release: reopened")
    era.done(B, t, era.claim(B, t))
    era.revise(t, "v2", reopen=True)


def reviews(era: Era) -> None:
    """Verdicts the third release recorded after its upgrade (see the module docstring)."""
    from dispatchboard.acceptance import TrustedCheck  # the first release has no such module

    t = 1  # "plain done": a first-release completion, reviewed with an idempotency key
    era.tick()
    done = era.s.get_task(t).completion_event_id
    era.s.review(  # type: ignore[attr-defined]
        MANAGER, t, "accepted", reason="ok", expected_completion=done, idempotency_key="review-1"
    )
    t = era.create("third release: trusted by another check", acceptance="trusted:unit")
    gen = era.claim(A, t)
    era.tick()
    era.s.add_artifact(A, t, gen, name="result", uri="artifact://result", sha256=SHA)
    era.done(A, t, gen)
    era.tick()
    era.s.review(  # type: ignore[attr-defined]
        MANAGER,
        t,
        "accepted",
        reason="ok",
        expected_completion=era.s.get_task(t).completion_event_id,
        trusted_check=TrustedCheck("other", SHA, "pytest", 0),
    )


def dump(path: Path, out: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
        lines = [f"PRAGMA application_id = {app_id};"] if app_id else []
        lines += list(conn.iterdump())
    finally:
        conn.close()
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load(sql: Path, path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(sql.read_text(encoding="utf-8"))
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make")
    m.add_argument("out")
    u = sub.add_parser("upgrade")
    u.add_argument("source")
    u.add_argument("out")
    u.add_argument("--target", type=int, required=True)
    u.add_argument("--more", action="store_true")
    u.add_argument("--review", action="store_true")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "board.db"
        clock = FakeClock()
        if args.cmd == "make":
            repo = SqliteRepository(str(db))
            scenario(Era(DispatchService(repo, clock, max_ttl=86_400), clock))
        else:
            load(Path(args.source), db)
            repo = SqliteRepository(str(db), migrate=False)
            repo.migrate(target=args.target)
            if args.more:
                clock.advance(86_400)
                more(Era(DispatchService(repo, clock, max_ttl=86_400), clock))
            if args.review:
                clock.advance(86_400)
                reviews(Era(DispatchService(repo, clock, max_ttl=86_400), clock))
        repo.close()
        dump(db, Path(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
