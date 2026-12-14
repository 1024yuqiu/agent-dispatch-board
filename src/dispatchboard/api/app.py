"""FastAPI application: REST API, SSE stream, web UI and background reaper."""

import asyncio
import hashlib
import json
import logging
import re
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__
from ..acceptance import TrustedCheck
from ..clock import Clock, SystemClock
from ..config import Settings
from ..errors import DomainError, PreconditionRequired, ValidationFailed
from ..evals import EvalReport, compute_metrics
from ..models import Actor, Role, TaskFilter, TaskStatus
from ..service import DispatchService, Outcome
from ..storage.base import Repository
from ..storage.sqlite import BUSY_TIMEOUT_MS, SqliteRepository, load_migrations
from .observability import RequestContextMiddleware, configure_logging, current_request_id
from .schemas import (
    INT64_MAX,
    AckIn,
    ArtifactReport,
    BoardColumnOut,
    BoardOut,
    CheckIn,
    ClaimIn,
    ConfigOut,
    CreateTaskIn,
    EventOut,
    EventPageOut,
    ForceIn,
    LegacyReplayDetail,
    LegacyReplayOut,
    NoteReport,
    ProgressReport,
    ReleaseIn,
    RenewIn,
    ReplayOut,
    ReportIn,
    ReviewIn,
    ReviseIn,
    RevisionOut,
    RevisionPageOut,
    StatusReport,
    SummaryOut,
    TaskDetailOut,
    TaskListOut,
    TaskOut,
    WhoAmIOut,
)

log = logging.getLogger("dispatchboard.app")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
ANONYMOUS = Actor("anonymous", Role.WORKER)
PROBLEM_JSON = "application/problem+json"
# Long enough for a reaper pass that waits the full busy timeout for the write lock.
SHUTDOWN_JOIN_SECONDS = BUSY_TIMEOUT_MS / 1000 + 10

TaskId = Annotated[int, PathParam(ge=1, le=INT64_MAX)]
Cursor = Annotated[int, Query(ge=0, le=INT64_MAX)]


def problem(
    status: int,
    title: str,
    detail: str,
    slug: str | None = None,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": f"/problems/{slug}" if slug else "about:blank",
        "title": title,
        "status": status,
        "detail": detail,
        "request_id": current_request_id(),
    }
    for key, value in (extra or {}).items():
        if key not in body and (value is not None or key == "holder"):
            body[key] = value
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(body, status_code=status, media_type=PROBLEM_JSON, headers=headers)


class _AuthError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    return value.strip() if scheme.lower() == "bearer" and value.strip() else None


ASCII_DECIMAL = re.compile(r"[0-9]{1,19}")  # str.isdigit() also accepts "²" and "١٢"


def _ascii_int(text: str) -> int | None:
    if not ASCII_DECIMAL.fullmatch(text):
        return None
    number = int(text)
    return number if number <= INT64_MAX else None


def parse_cursor(value: str | None) -> int | None:
    """A valid event cursor (``Last-Event-ID`` header) or ``None`` (ignored)."""
    if value is None:
        return None
    return _ascii_int(value.strip())


def parse_if_match(value: str | None) -> int | None:
    """``If-Match: "3"`` (or ``W/"3"`` or ``3``) -> 3; anything else is a 422."""
    if value is None:
        return None
    number = _ascii_int(value.strip().removeprefix("W/").strip('"'))
    if number is None or number < 1:
        raise ValidationFailed("If-Match must carry a brief revision number", field="If-Match")
    return number


class Reaper(threading.Thread):
    """Background expiry scans on a plain thread, so shutdown can join a pass in progress."""

    def __init__(self, service: DispatchService, interval: float, stop: threading.Event) -> None:
        super().__init__(name="reaper", daemon=True)
        self.service = service
        self.interval = interval
        self.stop = stop

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                reaped = self.service.reap_expired()
                if reaped:
                    log.info("reaped expired leases", extra={"task_ids": reaped})
            except Exception:  # pragma: no cover - keep the reaper alive
                log.exception("reaper pass failed")
            self.stop.wait(self.interval)


def create_app(
    settings: Settings | None = None,
    *,
    repo: Repository | None = None,
    clock: Clock | None = None,
    start_background: bool = True,
) -> FastAPI:
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level)
    owns_repo = repo is None
    repository: Repository = repo if repo is not None else SqliteRepository(settings.db_path)
    try:
        service = DispatchService(
            repository,
            clock or SystemClock(),
            expiry_policy=settings.expiry_policy,
            default_ttl=settings.default_ttl,
            min_ttl=settings.min_ttl,
            max_ttl=settings.max_ttl,
        )
    except BaseException:
        if owns_repo:  # no lifespan will ever close it
            repository.close()
        raise
    expected_schema = len(load_migrations())
    stopping = threading.Event()
    metrics_lock = threading.Lock()
    metrics_cache: list[tuple[int, EvalReport] | None] = [None]

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        threads: list[threading.Thread] = []
        if start_background:
            reaper = Reaper(service, settings.reaper_interval, stopping)
            reaper.start()
            threads.append(reaper)
            if settings.demo_live:
                from ..seed import run_live_crew

                crew = threading.Thread(
                    target=run_live_crew, args=(service, stopping), name="demo-crew", daemon=True
                )
                crew.start()
                threads.append(crew)
        app.state.background = threads
        log.info(
            "started",
            extra={"db": settings.db_path, "expiry_policy": settings.expiry_policy.value},
        )
        try:
            yield
        finally:
            stopping.set()
            # Join the threads that run synchronous database work *before* closing the
            # connections they may still be using (a pass can wait up to the busy timeout).
            for thread in threads:
                await asyncio.to_thread(thread.join, SHUTDOWN_JOIN_SECONDS)
            alive = [t.name for t in threads if t.is_alive()]
            if alive:  # pragma: no cover - only with a wedged database
                log.error("background work did not stop; leaving the database open: %s", alive)
            elif owns_repo:
                repository.close()

    app = FastAPI(
        title="agent-dispatch-board",
        version=__version__,
        summary="A shared task queue for AI coding agents with leases and fencing tokens.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.service = service
    app.state.stopping = stopping
    app.add_middleware(RequestContextMiddleware)

    # -- errors ------------------------------------------------------------------------------

    @app.exception_handler(DomainError)
    async def _domain_error(_: Request, exc: DomainError) -> JSONResponse:
        return problem(exc.status_code, exc.title, exc.detail, exc.slug, exc.extra)

    @app.exception_handler(_AuthError)
    async def _auth_error(_: Request, exc: _AuthError) -> JSONResponse:
        title = "Unauthorized" if exc.status == 401 else "Forbidden"
        return problem(exc.status, title, exc.detail, title.lower())

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"loc": list(e.get("loc", ())), "msg": e.get("msg"), "type": e.get("type")}
            for e in exc.errors()
        ]
        return problem(
            422,
            "Validation failed",
            "the request is invalid",
            "validation-failed",
            {"errors": errors},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return problem(exc.status_code, str(exc.detail), str(exc.detail))

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:  # pragma: no cover
        log.exception("unhandled error")
        return problem(500, "Internal server error", "an unexpected error occurred")

    # -- auth --------------------------------------------------------------------------------

    def _actor(authorization: str | None) -> Actor | None:
        token = _bearer(authorization)
        if token is None:
            return None
        actor = settings.tokens.authenticate(token)
        if actor is None:
            raise _AuthError(401, "invalid token")
        return actor

    def writer(authorization: Annotated[str | None, Header()] = None) -> Actor:
        actor = _actor(authorization)
        if actor is None:
            raise _AuthError(401, "a bearer token is required")
        return actor

    def reader(authorization: Annotated[str | None, Header()] = None) -> Actor:
        actor = _actor(authorization)
        if actor is not None:
            return actor
        if settings.public_read:
            return ANONYMOUS
        raise _AuthError(401, "a bearer token is required")

    Writer = Annotated[Actor, Depends(writer)]
    Reader = Annotated[Actor, Depends(reader)]

    def now() -> datetime:
        return service.clock.now()

    def respond(outcome: Outcome, response: Response) -> TaskOut | JSONResponse:
        """The outcome of this request. On a replay: the original outcome, with its lease
        fields as they were when it was recorded, plus ``replay.current``, the task now (the
        only place that says whether a lease is live now). A replay of a record from before
        outcomes were stored has no original outcome: its body is only ``replay``."""
        stamp = now()
        if not outcome.replayed:
            return TaskOut.build(outcome.task, stamp)
        response.headers["Idempotent-Replayed"] = "true"
        assert outcome.current is not None
        assert outcome.recorded_at is not None
        current = TaskOut.build(outcome.current, stamp)
        if not outcome.original_available:
            body = LegacyReplayOut(
                replay=LegacyReplayDetail(recorded_at=outcome.recorded_at, current=current)
            )
            headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
            return JSONResponse(
                body.model_dump(mode="json"),
                status_code=response.status_code or 200,
                headers=headers,
            )
        replay = ReplayOut(recorded_at=outcome.recorded_at, current=current)
        return TaskOut.build(outcome.task, outcome.recorded_at, replay)

    # -- system ------------------------------------------------------------------------------

    @app.get("/healthz", tags=["system"])
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["system"], response_model=None)
    def readyz() -> dict[str, Any] | JSONResponse:
        try:
            version = repository.schema_version()
        except Exception:
            log.exception("readiness check failed")
            return problem(503, "Not ready", "the service is not ready", "not-ready")
        if version != expected_schema:
            log.error(
                "readiness check failed: schema version mismatch",
                extra={"schema_version": version, "expected": expected_schema},
            )
            return problem(503, "Not ready", "the service is not ready", "not-ready")
        return {"status": "ready", "schema_version": version}

    @app.get("/api/whoami", response_model=WhoAmIOut, tags=["system"])
    def whoami(actor: Writer) -> WhoAmIOut:
        return WhoAmIOut(agent=actor.name, role=actor.role.value)

    @app.get("/api/config", response_model=ConfigOut, tags=["system"])
    def ui_config() -> ConfigOut:
        return ConfigOut(
            public_read=settings.public_read,
            demo=settings.demo,
            expiry_policy=settings.expiry_policy.value,
            min_ttl=service.min_ttl,
            default_ttl=service.default_ttl,
            max_ttl=service.max_ttl,
        )

    # -- tasks -------------------------------------------------------------------------------

    @app.get("/api/tasks", response_model=TaskListOut, tags=["tasks"])
    def list_tasks(
        _: Reader,
        status: Annotated[list[TaskStatus] | None, Query()] = None,
        owner: Annotated[str | None, Query(max_length=64)] = None,
        created_by: Annotated[str | None, Query(max_length=64)] = None,
        label: Annotated[str | None, Query(max_length=32)] = None,
        exclude_label: Annotated[str | None, Query(max_length=32)] = None,
        q: Annotated[str | None, Query(max_length=200)] = None,
        order: Annotated[str, Query(pattern="^(updated|queue|id)$")] = "updated",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0, le=INT64_MAX)] = 0,
    ) -> TaskListOut:
        flt = TaskFilter(
            statuses=tuple(status or ()),
            owner=owner,
            created_by=created_by,
            label=label,
            exclude_label=exclude_label,
            query=q,
            order=order,  # type: ignore[arg-type]  # validated by the pattern above
            limit=limit,
            offset=offset,
        )
        tasks, total = service.list_tasks(flt)  # one read snapshot: page and total agree
        stamp = now()
        return TaskListOut(
            items=[TaskOut.build(t, stamp) for t in tasks],
            total=total,
            limit=limit,
            offset=offset,
            server_time=stamp,
        )

    @app.post("/api/tasks", response_model=TaskOut, status_code=201, tags=["tasks"])
    def create_task(
        body: CreateTaskIn,
        actor: Writer,
        response: Response,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> TaskOut | JSONResponse:
        outcome = service.create_task_idempotent(
            actor,
            body.title,
            body.body,
            priority=body.priority,
            labels=body.labels,
            acceptance=body.acceptance,
            idempotency_key=idempotency_key,
        )
        response.headers["Location"] = f"/api/tasks/{outcome.task.id}"
        if outcome.replayed:
            response.status_code = 200
        return respond(outcome, response)

    @app.get("/api/summary", response_model=SummaryOut, tags=["tasks"])
    def summary(_: Reader) -> SummaryOut:
        with repository.snapshot() as view:
            counts = view.counts_by_status()
            last = view.max_event_id()
        return SummaryOut(
            counts={k.value: v for k, v in counts.items()},
            last_event_id=last,
            server_time=now(),
            expiry_policy=settings.expiry_policy.value,
        )

    @app.get("/api/board", response_model=BoardOut, tags=["tasks"])
    def board(
        _: Reader,
        q: Annotated[str | None, Query(max_length=200)] = None,
        exclude_label: Annotated[str | None, Query(max_length=32)] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 40,
    ) -> BoardOut:
        """Every column, the counts and the event cursor, read from one snapshot."""
        filters = [
            TaskFilter(
                statuses=(s,),
                query=q,
                exclude_label=exclude_label,
                order="queue" if s is TaskStatus.QUEUED else "updated",
                limit=limit,
            )
            for s in TaskStatus
        ]
        snap = service.board_snapshot(filters)
        stamp = now()
        return BoardOut(
            counts={k.value: v for k, v in snap.counts.items()},
            columns=[
                BoardColumnOut(
                    status=c.status.value,
                    items=[TaskOut.build(t, stamp) for t in c.tasks],
                    total=c.total,
                )
                for c in snap.columns
            ],
            cursor=snap.cursor,
            server_time=stamp,
            expiry_policy=settings.expiry_policy.value,
        )

    @app.get("/api/tasks/{task_id}", response_model=TaskDetailOut, tags=["tasks"])
    def get_task(
        task_id: TaskId,
        _: Reader,
        response: Response,
        events_limit: Annotated[int, Query(ge=1, le=500)] = 100,
        events_before: Annotated[int | None, Query(ge=1, le=INT64_MAX)] = None,
        revisions_limit: Annotated[int, Query(ge=1, le=500)] = 50,
    ) -> TaskDetailOut:
        detail = service.get_task_detail(
            task_id,
            events_limit=events_limit,
            events_before=events_before,
            revisions_limit=revisions_limit,
        )
        stamp = now()
        base = TaskOut.build(detail.task, stamp)
        out = TaskDetailOut(
            **base.model_dump(),
            revisions=[RevisionOut.build(r) for r in detail.revisions],
            revisions_total=detail.revisions_total,
            events=[EventOut.build(e) for e in detail.events],
            events_total=detail.events_total,
            cursor=detail.cursor,
            server_time=stamp,
        )
        # This representation changes with every event (and with the time left on a lease): its
        # validator is a weak tag of the task's state and history, not the brief revision.
        state = f"{detail.task.id}:{detail.task.updated_at.isoformat()}:{detail.cursor}"
        response.headers["ETag"] = f'W/"{hashlib.sha256(state.encode()).hexdigest()[:20]}"'
        response.headers["Brief-Revision"] = str(detail.task.revision)
        return out

    @app.get("/api/tasks/{task_id}/brief", response_model=RevisionOut, tags=["tasks"])
    def get_brief(task_id: TaskId, _: Reader, response: Response) -> RevisionOut:
        """The current brief revision. Its strong ETag is what ``If-Match`` on a revision
        names, so a read-modify-write of the brief cannot silently overwrite another edit."""
        task = service.get_task(task_id)
        revisions, _total = service.get_revisions_page(task_id, after=task.revision - 1, limit=1)
        response.headers["ETag"] = f'"{task.revision}"'
        return RevisionOut.build(revisions[0])

    @app.get("/api/tasks/{task_id}/revisions", response_model=RevisionPageOut, tags=["tasks"])
    def get_revisions(
        task_id: TaskId,
        _: Reader,
        after: Cursor = 0,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> RevisionPageOut:
        items, total = service.get_revisions_page(task_id, after=after, limit=limit)
        more = len(items) == limit and items[-1].revision < total
        return RevisionPageOut(
            items=[RevisionOut.build(r) for r in items],
            total=total,
            next_after=items[-1].revision if more else None,
        )

    @app.get("/api/tasks/{task_id}/events", response_model=EventPageOut, tags=["tasks"])
    def get_events(
        task_id: TaskId,
        _: Reader,
        after: Cursor = 0,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> EventPageOut:
        items, total = service.get_events_page(task_id, after_id=after, limit=limit)
        return EventPageOut(
            items=[EventOut.build(e) for e in items],
            total=total,
            next_after=items[-1].id if len(items) == limit else None,
        )

    @app.post(
        "/api/tasks/{task_id}/revisions", response_model=TaskOut, status_code=201, tags=["tasks"]
    )
    def revise_task(
        task_id: TaskId,
        body: ReviseIn,
        actor: Writer,
        response: Response,
        if_match: Annotated[str | None, Header()] = None,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> TaskOut | JSONResponse:
        from_header = parse_if_match(if_match)
        expected = body.expected_revision
        if expected is not None and from_header is not None and expected != from_header:
            raise ValidationFailed(
                "expected_revision and If-Match disagree", field="expected_revision"
            )
        expected = expected if expected is not None else from_header
        if expected is None:
            raise PreconditionRequired(
                "send the revision your edit is based on (expected_revision or If-Match)",
                field="expected_revision",
            )
        outcome = service.revise_task_idempotent(
            actor,
            task_id,
            body.title,
            body.body,
            expected_revision=expected,
            reopen=body.reopen,
            expected_completion=body.expected_completion,
            expected_generation=body.expected_generation,
            idempotency_key=idempotency_key,
        )
        return respond(outcome, response)

    # -- leases ------------------------------------------------------------------------------

    @app.post("/api/tasks/{task_id}/claim", response_model=TaskOut, tags=["leases"])
    def claim(task_id: TaskId, actor: Writer, body: ClaimIn | None = None) -> TaskOut:
        body = body or ClaimIn()
        task = service.claim(
            actor,
            task_id,
            ttl_seconds=body.ttl_seconds,
            force=body.force,
            expected_completion=body.expected_completion,
        )
        return TaskOut.build(task, now())

    @app.post("/api/tasks/{task_id}/renew", response_model=TaskOut, tags=["leases"])
    def renew(task_id: TaskId, body: RenewIn, actor: Writer) -> TaskOut:
        task = service.renew(actor, task_id, body.generation, ttl_seconds=body.ttl_seconds)
        return TaskOut.build(task, now())

    @app.post("/api/tasks/{task_id}/ack", response_model=TaskOut, tags=["leases"])
    def acknowledge(
        task_id: TaskId,
        body: AckIn,
        actor: Writer,
        response: Response,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> TaskOut | JSONResponse:
        outcome = service.acknowledge_idempotent(
            actor, task_id, body.generation, body.revision, idempotency_key=idempotency_key
        )
        return respond(outcome, response)

    @app.post("/api/tasks/{task_id}/report", response_model=TaskOut, tags=["leases"])
    def report(task_id: TaskId, body: ReportIn, actor: Writer) -> TaskOut:
        if isinstance(body, ProgressReport):
            task = service.report_progress(
                actor, task_id, body.generation, percent=body.percent, message=body.message
            )
        elif isinstance(body, StatusReport):
            task = service.report_status(
                actor,
                task_id,
                body.generation,
                body.status,
                message=body.message,
                revision=body.revision,
            )
        elif isinstance(body, NoteReport):
            task = service.add_note(actor, task_id, body.generation, body.text)
        else:
            assert isinstance(body, ArtifactReport)
            task = service.add_artifact(
                actor, task_id, body.generation, name=body.name, uri=body.uri, sha256=body.sha256
            )
        return TaskOut.build(task, now())

    @app.post("/api/tasks/{task_id}/release", response_model=TaskOut, tags=["leases"])
    def release(task_id: TaskId, body: ReleaseIn, actor: Writer) -> TaskOut:
        task = service.release(actor, task_id, body.generation, reason=body.reason)
        return TaskOut.build(task, now())

    @app.post("/api/tasks/{task_id}/force", response_model=TaskOut, tags=["leases"])
    def force(
        task_id: TaskId,
        body: ForceIn,
        actor: Writer,
        response: Response,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> TaskOut | JSONResponse:
        outcome = service.force_takeover_idempotent(
            actor,
            task_id,
            reason=body.reason,
            new_owner=body.agent,
            ttl_seconds=body.ttl_seconds,
            expected_completion=body.expected_completion,
            idempotency_key=idempotency_key,
        )
        return respond(outcome, response)

    # -- verified completion -----------------------------------------------------------------

    @app.post("/api/tasks/{task_id}/review", response_model=TaskOut, tags=["acceptance"])
    def review(
        task_id: TaskId,
        body: ReviewIn,
        actor: Writer,
        response: Response,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> TaskOut | JSONResponse:
        check = None
        if body.trusted_check is not None:
            check = TrustedCheck(**body.trusted_check.model_dump())
        outcome = service.review_idempotent(
            actor,
            task_id,
            body.verdict,
            reason=body.reason,
            expected_completion=body.expected_completion,
            reopen=body.reopen,
            trusted_check=check,
            idempotency_key=idempotency_key,
        )
        return respond(outcome, response)

    @app.post("/api/tasks/{task_id}/check", response_model=TaskOut, tags=["acceptance"])
    def check(
        task_id: TaskId,
        actor: Writer,
        response: Response,
        body: CheckIn | None = None,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> TaskOut | JSONResponse:
        body = body or CheckIn()
        outcome = service.run_acceptance_check_idempotent(
            actor,
            task_id,
            expected_completion=body.expected_completion,
            reopen=body.reopen,
            idempotency_key=idempotency_key,
        )
        return respond(outcome, response)

    # -- metrics -----------------------------------------------------------------------------

    def _report() -> EvalReport:
        entry = metrics_cache[0]
        if entry is not None and entry[0] == repository.max_event_id():
            return entry[1]
        with metrics_lock:  # one recomputation at a time; the others reuse its result
            entry = metrics_cache[0]
            if entry is not None and entry[0] == repository.max_event_id():
                return entry[1]
            report = compute_metrics(
                repository.iter_events(),
                legacy_through=repository.event_formats().second_through,
            )
            # Keyed by the newest event the report actually saw, never by an earlier reading.
            metrics_cache[0] = (report.last_event_id, report)
            return report

    app.state.metrics_report = _report

    @app.get("/api/metrics", tags=["metrics"])
    def metrics(_: Reader) -> dict[str, Any]:
        """The eval report, plus `operations`: the reaper's passes and failing tasks."""
        return {**_report().to_dict(), "operations": {"reaper": service.reaper_stats()}}

    # -- live stream -------------------------------------------------------------------------

    @app.get("/events/stream", tags=["stream"])
    async def stream(
        request: Request,
        after: Annotated[int | None, Query(ge=0, le=INT64_MAX)] = None,
        task_id: Annotated[int | None, Query(ge=1, le=INT64_MAX)] = None,
        max_events: Annotated[int | None, Query(ge=1, le=100_000)] = None,
        authorization: Annotated[str | None, Header()] = None,
        last_event_id: Annotated[str | None, Header()] = None,
    ) -> StreamingResponse:
        """Tail the event log. Authenticate with the Authorization header (never the URL).

        The starting cursor is the larger of ``?after=`` and a valid ``Last-Event-ID`` header,
        so a reconnect (which repeats the original URL) resumes after the last delivered event.
        """
        actor = _actor(authorization)
        if actor is None and not settings.public_read:
            raise _AuthError(401, "a bearer token is required")
        cursors = [c for c in (after, parse_cursor(last_event_id)) if c is not None]
        start = max(cursors) if cursors else await asyncio.to_thread(repository.max_event_id)
        generator = event_stream(
            repository,
            request,
            start,
            task_id=task_id,
            max_events=max_events,
            poll=settings.sse_poll_interval,
            heartbeat=settings.sse_heartbeat,
            stopping=stopping,
        )
        return StreamingResponse(
            generator,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # -- web UI ------------------------------------------------------------------------------

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    return app


async def event_stream(
    repository: Repository,
    request: Request | None,
    after: int,
    *,
    task_id: int | None = None,
    max_events: int | None = None,
    poll: float = 0.5,
    heartbeat: float = 15.0,
    stopping: threading.Event | None = None,
) -> AsyncIterator[str]:
    """Server-Sent Events: tail the event log by id. Works across processes (it polls)."""
    last = after
    sent = 0
    idle = 0.0
    yield f"retry: 2000\nid: {last}\n\n"
    while stopping is None or not stopping.is_set():
        if request is not None and await request.is_disconnected():
            return
        batch = await asyncio.to_thread(
            repository.get_events, after_id=last, limit=200, task_id=task_id
        )
        for ev in batch:
            payload = EventOut.build(ev).model_dump(mode="json")
            yield f"id: {ev.id}\nevent: {ev.type.value}\ndata: {json.dumps(payload)}\n\n"
            last = ev.id
            sent += 1
            if max_events is not None and sent >= max_events:
                return
        if batch:
            idle = 0.0
            continue
        await asyncio.sleep(poll)
        idle += poll
        if idle >= heartbeat:
            idle = 0.0
            yield ": keep-alive\n\n"
