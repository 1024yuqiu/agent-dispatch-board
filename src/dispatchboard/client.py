"""Python client SDK for the board API, used by the CLI, the MCP server and the simulator.

Responses are typed (:mod:`dispatchboard.types`). Every command that must not happen twice
(create, revise, force takeover, review, check, acknowledge) sends an ``Idempotency-Key``
automatically and is retried with the same key after a timeout or a dropped connection, so a retry
can never create a second task, issue a second generation or judge a later completion. A replayed
response carries the original outcome; ``response["replay"]["current"]`` is the task now. Pass
your own ``idempotency_key`` to reconcile across processes (the CLI's ``--idempotency-key``).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from types import TracebackType
from typing import Any, Self, cast

import httpx

from .types import (
    BoardDict,
    ConfigDict,
    EventDict,
    EventPageDict,
    RevisionPageDict,
    SummaryDict,
    TaskDetailDict,
    TaskDict,
    TaskPageDict,
    TrustedCheckDict,
    WhoAmIDict,
)

JSON = dict[str, Any]


class ApiError(Exception):
    """An HTTP error carrying the server's problem+json body."""

    def __init__(self, status: int, problem: JSON) -> None:
        self.status = status
        self.problem = problem
        super().__init__(f"{status} {problem.get('title', '')}: {problem.get('detail', '')}")

    @property
    def reason(self) -> str | None:
        value = self.problem.get("reason")
        return str(value) if value is not None else None

    @property
    def slug(self) -> str:
        return str(self.problem.get("type", "")).rsplit("/", 1)[-1]


class AuthError(ApiError):
    pass


class NotFoundError(ApiError):
    pass


class ConflictError(ApiError):
    """409: claim rejected, write fenced, stale revision or invalid transition.

    See ``slug`` and ``reason``.
    """

    @property
    def fenced(self) -> bool:
        """You no longer own the task: stop working on it."""
        return self.slug == "fence-rejected"

    @property
    def stale_revision(self) -> bool:
        """You still own the task but the brief changed: read it and acknowledge it."""
        return self.slug == "stale-revision"


def _raise_for(response: httpx.Response) -> None:
    if response.is_success:
        return
    try:
        problem = response.json()
        if not isinstance(problem, dict):
            problem = {"detail": str(problem)}
    except ValueError:
        problem = {"title": response.reason_phrase, "detail": response.text[:500]}
    status = response.status_code
    cls: type[ApiError] = ApiError
    if status in (401, 403):
        cls = AuthError
    elif status == 404:
        cls = NotFoundError
    elif status == 409:
        cls = ConflictError
    raise cls(status, problem)


class DispatchClient:
    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        *,
        timeout: float = 10.0,
        retries: int = 3,
        retry_backoff: float = 0.5,
        transport: httpx.BaseTransport | None = None,
        http: httpx.Client | None = None,
    ) -> None:
        # Auth goes on every request (not on the client) so a shared ``http`` client can serve
        # several identities, e.g. in tests.
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._owns_http = http is None
        self._retries = max(0, retries)
        self._backoff = retry_backoff
        self._http = http or httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=transport
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def _request(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> Any:
        response = self._http.request(
            method, path, headers={**self._headers, **(headers or {})}, **kwargs
        )
        _raise_for(response)
        return response.json()

    def _idempotent(self, method: str, path: str, key: str | None, **kwargs: Any) -> Any:
        """Send with an Idempotency-Key and retry transport failures with the same key."""
        headers = {"Idempotency-Key": key or f"sdk-{uuid.uuid4().hex}"}
        attempt = 0
        while True:
            try:
                return self._request(method, path, headers=headers, **kwargs)
            except httpx.TransportError:
                if attempt >= self._retries:
                    raise
                attempt += 1
                time.sleep(self._backoff * attempt)

    # -- system ------------------------------------------------------------------------------

    def health(self) -> JSON:
        result: JSON = self._request("GET", "/healthz")
        return result

    def ready(self) -> JSON:
        result: JSON = self._request("GET", "/readyz")
        return result

    def whoami(self) -> WhoAmIDict:
        return cast(WhoAmIDict, self._request("GET", "/api/whoami"))

    def config(self) -> ConfigDict:
        return cast(ConfigDict, self._request("GET", "/api/config"))

    # -- reads -------------------------------------------------------------------------------

    def list_tasks(
        self,
        *,
        status: str | list[str] | None = None,
        owner: str | None = None,
        label: str | None = None,
        exclude_label: str | None = None,
        q: str | None = None,
        order: str = "updated",
        limit: int = 100,
        offset: int = 0,
    ) -> TaskPageDict:
        params: dict[str, Any] = {"order": order, "limit": limit, "offset": offset}
        if status:
            params["status"] = [status] if isinstance(status, str) else status
        for key, value in (
            ("owner", owner),
            ("label", label),
            ("exclude_label", exclude_label),
            ("q", q),
        ):
            if value:
                params[key] = value
        return cast(TaskPageDict, self._request("GET", "/api/tasks", params=params))

    def get_task(self, task_id: int, *, events_limit: int = 100) -> TaskDetailDict:
        return cast(
            TaskDetailDict,
            self._request("GET", f"/api/tasks/{task_id}", params={"events_limit": events_limit}),
        )

    def events_page(self, task_id: int, *, after: int = 0, limit: int = 500) -> EventPageDict:
        return cast(
            EventPageDict,
            self._request(
                "GET", f"/api/tasks/{task_id}/events", params={"after": after, "limit": limit}
            ),
        )

    def iter_events(self, task_id: int, *, page_size: int = 500) -> Iterator[EventDict]:
        """Every event of a task, oldest first, one bounded page at a time."""
        after = 0
        while True:
            page = self.events_page(task_id, after=after, limit=page_size)
            yield from page["items"]
            if page["next_after"] is None:
                return
            after = page["next_after"]

    def revisions_page(self, task_id: int, *, after: int = 0, limit: int = 100) -> RevisionPageDict:
        return cast(
            RevisionPageDict,
            self._request(
                "GET", f"/api/tasks/{task_id}/revisions", params={"after": after, "limit": limit}
            ),
        )

    def summary(self) -> SummaryDict:
        return cast(SummaryDict, self._request("GET", "/api/summary"))

    def board(self, *, limit: int = 40) -> BoardDict:
        return cast(BoardDict, self._request("GET", "/api/board", params={"limit": limit}))

    def metrics(self) -> JSON:
        result: JSON = self._request("GET", "/api/metrics")
        return result

    # -- manager -----------------------------------------------------------------------------

    def create_task(
        self,
        title: str,
        body: str = "",
        *,
        priority: int = 0,
        labels: list[str] | None = None,
        acceptance: str | None = None,
        idempotency_key: str | None = None,
    ) -> TaskDict:
        payload = {
            "title": title,
            "body": body,
            "priority": priority,
            "labels": labels or [],
            "acceptance": acceptance,
        }
        return cast(TaskDict, self._idempotent("POST", "/api/tasks", idempotency_key, json=payload))

    def revise_task(
        self,
        task_id: int,
        title: str,
        body: str,
        *,
        expected_revision: int,
        reopen: bool = False,
        expected_completion: int | None = None,
        expected_generation: int | None = None,
        idempotency_key: str | None = None,
    ) -> TaskDict:
        """Append a revision. Reopening a done/failed task needs its ``expected_completion``;
        reopening unfinished work needs the ``expected_generation`` it revokes."""
        payload: JSON = {
            "title": title,
            "body": body,
            "reopen": reopen,
            "expected_revision": expected_revision,
            "expected_completion": expected_completion,
        }
        if expected_generation is not None:
            payload["expected_generation"] = expected_generation
        return cast(
            TaskDict,
            self._idempotent(
                "POST", f"/api/tasks/{task_id}/revisions", idempotency_key, json=payload
            ),
        )

    def force_takeover(
        self,
        task_id: int,
        reason: str,
        *,
        agent: str | None = None,
        ttl_seconds: float | None = None,
        expected_completion: int | None = None,
        idempotency_key: str | None = None,
    ) -> TaskDict:
        """Take over; on a task whose completion was accepted, name it (``expected_completion``)."""
        payload: JSON = {"reason": reason, "agent": agent, "ttl_seconds": ttl_seconds}
        if expected_completion is not None:
            payload["expected_completion"] = expected_completion
        return cast(
            TaskDict,
            self._idempotent("POST", f"/api/tasks/{task_id}/force", idempotency_key, json=payload),
        )

    def review(
        self,
        task_id: int,
        verdict: str,
        *,
        reason: str,
        expected_completion: int,
        reopen: bool = True,
        trusted_check: TrustedCheckDict | None = None,
        idempotency_key: str | None = None,
    ) -> TaskDict:
        """Record a verdict on completion ``expected_completion`` (optionally a trusted check)."""
        payload: JSON = {
            "verdict": verdict,
            "reason": reason,
            "reopen": reopen,
            "expected_completion": expected_completion,
        }
        if trusted_check is not None:
            payload["trusted_check"] = dict(trusted_check)
        return cast(
            TaskDict,
            self._idempotent("POST", f"/api/tasks/{task_id}/review", idempotency_key, json=payload),
        )

    def check(
        self,
        task_id: int,
        *,
        expected_completion: int,
        reopen: bool = True,
        idempotency_key: str | None = None,
    ) -> TaskDict:
        payload = {"reopen": reopen, "expected_completion": expected_completion}
        return cast(
            TaskDict,
            self._idempotent("POST", f"/api/tasks/{task_id}/check", idempotency_key, json=payload),
        )

    # -- worker ------------------------------------------------------------------------------

    def claim(
        self,
        task_id: int,
        *,
        ttl_seconds: float | None = None,
        force: bool = False,
        expected_completion: int | None = None,
    ) -> TaskDict:
        payload: JSON = {"ttl_seconds": ttl_seconds, "force": force}
        if expected_completion is not None:
            payload["expected_completion"] = expected_completion
        return cast(TaskDict, self._request("POST", f"/api/tasks/{task_id}/claim", json=payload))

    def renew(
        self, task_id: int, generation: int | None, *, ttl_seconds: float | None = None
    ) -> TaskDict:
        payload = {"generation": generation, "ttl_seconds": ttl_seconds}
        return cast(TaskDict, self._request("POST", f"/api/tasks/{task_id}/renew", json=payload))

    def acknowledge(
        self,
        task_id: int,
        generation: int | None,
        revision: int,
        *,
        idempotency_key: str | None = None,
    ) -> TaskDict:
        """Acknowledge brief ``revision``; the response carries your new generation."""
        payload = {"generation": generation, "revision": revision}
        return cast(
            TaskDict,
            self._idempotent("POST", f"/api/tasks/{task_id}/ack", idempotency_key, json=payload),
        )

    def _report(self, task_id: int, payload: JSON) -> TaskDict:
        return cast(TaskDict, self._request("POST", f"/api/tasks/{task_id}/report", json=payload))

    def progress(
        self,
        task_id: int,
        generation: int | None,
        *,
        percent: int | None = None,
        message: str | None = None,
    ) -> TaskDict:
        return self._report(
            task_id,
            {"type": "progress", "generation": generation, "percent": percent, "message": message},
        )

    def set_status(
        self,
        task_id: int,
        generation: int | None,
        status: str,
        *,
        message: str | None = None,
        revision: int | None = None,
    ) -> TaskDict:
        payload: JSON = {
            "type": "status",
            "generation": generation,
            "status": status,
            "message": message,
        }
        if revision is not None:
            payload["revision"] = revision
        return self._report(task_id, payload)

    def complete(
        self,
        task_id: int,
        generation: int | None,
        *,
        revision: int,
        message: str | None = None,
    ) -> TaskDict:
        """Report done against brief ``revision``, the one you worked on (required)."""
        return self.set_status(task_id, generation, "done", message=message, revision=revision)

    def fail(
        self,
        task_id: int,
        generation: int | None,
        *,
        message: str | None = None,
        revision: int | None = None,
    ) -> TaskDict:
        """Report failed; ``revision`` names the brief revision you gave up on, if known."""
        return self.set_status(task_id, generation, "failed", message=message, revision=revision)

    def note(self, task_id: int, generation: int | None, text: str) -> TaskDict:
        return self._report(task_id, {"type": "note", "generation": generation, "text": text})

    def artifact(
        self,
        task_id: int,
        generation: int | None,
        *,
        name: str,
        uri: str,
        sha256: str | None = None,
    ) -> TaskDict:
        return self._report(
            task_id,
            {
                "type": "artifact",
                "generation": generation,
                "name": name,
                "uri": uri,
                "sha256": sha256,
            },
        )

    def release(
        self, task_id: int, generation: int | None, *, reason: str | None = None
    ) -> TaskDict:
        payload = {"generation": generation, "reason": reason}
        return cast(TaskDict, self._request("POST", f"/api/tasks/{task_id}/release", json=payload))
