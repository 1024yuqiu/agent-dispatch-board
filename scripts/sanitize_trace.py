"""Turn a board's event log (and an experiment's metrics) into something that can be published.

The sanitizer is an **allowlist**: every event type has a schema that names each field it may
carry and how that field is published. A field or an event type that is not in the schema is an
error (:class:`UnknownField`), never passed through, so nothing new reaches a published trace
without someone deciding how to publish it.

* principals (actors, holders, owners, observers, evicted and done-by workers) become "Agent A",
  "Agent B", ... in order of first appearance, the managers become "manager";
* free text (notes, messages, reasons, titles, artifact names and URIs, check commands) becomes
  its length;
* digests are shortened to 12 characters; check names become "check-1", "check-2", ...;
* every timestamp, nested ones included (lease deadlines, expiry times), becomes seconds since
  the first event; labels are counted, an acceptance requirement keeps only its kind.

    python scripts/sanitize_trace.py events.json --manager manager -o trace.jsonl [--md trace.md]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

SHA = re.compile(r"^[0-9a-f]{64}$")
SYSTEM = frozenset({"system", "reaper"})
STATUSES = frozenset({"queued", "running", "blocked", "done", "failed"})
VERDICTS = frozenset({"accepted", "rejected"})
METHODS = frozenset({"review", "trusted_check", "evidence_check", "manager_override"})
CAUSES = frozenset(
    {
        "claim",
        "force_takeover",
        "lease_expired",
        "report",
        "release",
        "reopen",
        "review_rejected",
        "evidence_rejected",
    }
)
REJECT_REASONS = frozenset(
    {
        "stale_generation",
        "stale_revision",
        "not_lease_holder",
        "missing_generation",
        "no_lease",
        "lease_expired",
        "held_by_other",
        "held_by_you",
        "terminal_status",
    }
)
RELEASE_REASONS = frozenset({"released", "reopened", "done", "failed"})
REVOKE_REASONS = frozenset({"reopen", "review_rejected", "evidence_rejected"})
OPS = frozenset(
    {"progress", "renew", "release", "acknowledge", "note", "artifact"}
    | {f"status:{s}" for s in ("running", "blocked", "done", "failed")}
)


class UnknownField(ValueError):
    """An event (or metrics) field that the publication schema does not know."""


Rule = Callable[["Sanitizer", Any], Any] | dict[str, Any]


def _int(_: Sanitizer, v: Any) -> Any:
    if v is None or (isinstance(v, int) and not isinstance(v, bool)):
        return v
    raise UnknownField(f"expected an integer, got {type(v).__name__}")


def _num(_: Sanitizer, v: Any) -> Any:
    if v is None or (isinstance(v, int | float) and not isinstance(v, bool)):
        return v
    raise UnknownField(f"expected a number, got {type(v).__name__}")


def _bool(_: Sanitizer, v: Any) -> Any:
    if v is None or isinstance(v, bool):
        return v
    raise UnknownField(f"expected a boolean, got {type(v).__name__}")


def _vocab(words: frozenset[str]) -> Callable[[Sanitizer, Any], Any]:
    def rule(_: Sanitizer, v: Any) -> Any:
        return v if v is None or v in words else "<other>"

    return rule


def _text(_: Sanitizer, v: Any) -> Any:
    return None if v is None else f"<{len(str(v))} chars>"


def _digest(_: Sanitizer, v: Any) -> Any:
    if v is None:
        return None
    return str(v)[:12] if isinstance(v, str) and SHA.fullmatch(v) else "<not a digest>"


def _principal(s: Sanitizer, v: Any) -> Any:
    return s.alias(v)


def _time(s: Sanitizer, v: Any) -> Any:
    return s.relative(v)


def _check_name(s: Sanitizer, v: Any) -> Any:
    return s.check_alias(v)


def _acceptance(_: Sanitizer, v: Any) -> Any:
    if v is None:
        return None
    text = str(v)
    return text.split(":", 1)[0] if ":" in text else ("review" if text == "review" else "<other>")


def _count(_: Sanitizer, v: Any) -> Any:
    return len(v) if isinstance(v, list) else None


def _ids(_: Sanitizer, v: Any) -> Any:
    if not isinstance(v, list) or not all(isinstance(i, int) for i in v):
        raise UnknownField("expected a list of event ids")
    return list(v)


DISPLACED = {
    "event_id": _int,
    "revision": _int,
    "review_state": _vocab(VERDICTS),
    "review_method": _vocab(METHODS),
}
GRANT = {
    "generation": _int,
    "ttl_seconds": _num,
    "expires_at": _time,
    "from_status": _vocab(STATUSES),
    "revision": _int,
    "sha256": _digest,
    "displaced_completion": DISPLACED,
}
SCHEMAS: dict[str, dict[str, Rule]] = {
    "created": {
        "revision": _int,
        "sha256": _digest,
        "title": _text,
        "priority": _int,
        "labels": _count,
        "acceptance": _acceptance,
    },
    "revised": {
        "revision": _int,
        "previous_revision": _int,
        "sha256": _digest,
        "title": _text,
        "holder": _principal,
        "generation": _int,
        "holder_must_ack": _bool,
    },
    "claimed": {**GRANT, "forced": _bool},
    "force_takeover": {
        **GRANT,
        "evicted": _principal,
        "evicted_generation": _int,
        "new_owner": _principal,
        "reason": _text,
    },
    "renewed": {"generation": _int, "ttl_seconds": _num, "expires_at": _time, "extended": _bool},
    "acknowledged": {
        "generation": _int,
        "previous_generation": _int,
        "revision": _int,
        "previous_revision": _int,
        "sha256": _digest,
        "expires_at": _time,
        "progress_retained": _int,
    },
    "progress": {"generation": _int, "percent": _int, "message": _text},
    "status": {
        "from": _vocab(STATUSES),
        "to": _vocab(STATUSES),
        "cause": _vocab(CAUSES),
        "generation": _int,
        "revision": _int,
        "presented_revision": _int,
        "claimed_revision": _int,
        "sha256": _digest,
        "message": _text,
    },
    "note": {"generation": _int, "text": _text},
    "artifact": {
        "generation": _int,
        "name": _text,
        "uri": _text,
        "sha256": _digest,
        "revision": _int,
    },
    "released": {"generation": _int, "reason": _vocab(RELEASE_REASONS), "message": _text},
    "lease_expired": {
        "holder": _principal,
        "generation": _int,
        "expired_at": _time,
        "observed_by": _principal,
        "policy": _vocab(frozenset({"requeue", "block"})),
    },
    "claim_rejected": {
        "reason": _vocab(REJECT_REASONS),
        "status": _vocab(STATUSES),
        "holder": _principal,
        "holder_generation": _int,
        "expires_at": _time,
    },
    "fence_rejected": {
        "op": _vocab(OPS),
        "reason": _vocab(REJECT_REASONS),
        "presented_generation": _int,
        "current_generation": _int,
        "holder": _principal,
        "lease_live": _bool,
        "presented_revision": _int,
        "claimed_revision": _int,
        "current_revision": _int,
    },
    "revoked": {
        "generation": _int,
        "holder": _principal,
        "reason": _vocab(REVOKE_REASONS),
        "progress_reset": _int,
    },
    "reviewed": {
        "verdict": _vocab(VERDICTS),
        "reason": _text,
        "method": _vocab(METHODS),
        "checker": _check_name,
        "completion_event_id": _int,
        "revision": _int,
        "sha256": _digest,
        "generation": _int,
        "done_by": _principal,
        "attribution": _vocab(frozenset({"recorded", "legacy"})),
        "evidence": _ids,
        "override": {"required": _acceptance},
        "check": {
            "name": _check_name,
            "command": _text,
            "exit_code": _int,
            "output_sha256": _digest,
            "suite_sha256": _digest,
            "artifact": {"event_id": _int, "name": _text, "sha256": _digest},
        },
    },
}


def _parse_time(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


class Sanitizer:
    """One publication: the aliases are shared by the trace and the metrics it goes with."""

    def __init__(self, *, managers: Iterable[str], start: Any = None) -> None:
        self.managers = set(managers)
        self.aliases: dict[str, str] = {}
        self.checks: dict[str, str] = {}
        self.start = _parse_time(start) if start is not None else None

    def alias(self, name: Any) -> Any:
        if name is None or name in SYSTEM:
            return name
        if not isinstance(name, str):
            raise UnknownField("a principal must be a name")
        if name in self.managers:
            return "manager"
        if name not in self.aliases:
            self.aliases[name] = f"Agent {chr(ord('A') + len(self.aliases))}"
        return self.aliases[name]

    def check_alias(self, name: Any) -> Any:
        if name is None:
            return None
        key = str(name)
        if key not in self.checks:
            self.checks[key] = f"check-{len(self.checks) + 1}"
        return self.checks[key]

    def relative(self, value: Any) -> Any:
        if value is None:
            return None
        try:
            when = _parse_time(value)
        except ValueError as exc:
            raise UnknownField(f"not a timestamp: {exc}") from exc
        if self.start is None:
            self.start = when
        return round((when - self.start).total_seconds(), 3)

    def _apply(self, schema: Mapping[str, Rule], data: Any, where: str) -> dict[str, Any]:
        if not isinstance(data, Mapping):
            raise UnknownField(f"{where}: expected an object")
        out: dict[str, Any] = {}
        for key, value in data.items():
            rule = schema.get(key)
            if rule is None:
                raise UnknownField(f"{where}: field {key!r} is not in the publication schema")
            if isinstance(rule, dict):
                out[key] = None if value is None else self._apply(rule, value, f"{where}.{key}")
            else:
                try:
                    out[key] = rule(self, value)
                except UnknownField as exc:
                    raise UnknownField(f"{where}.{key}: {exc}") from exc
        return out

    def event(self, e: Mapping[str, Any]) -> dict[str, Any]:
        kind = str(e.get("type"))
        schema = SCHEMAS.get(kind)
        if schema is None:
            raise UnknownField(f"event {e.get('id')}: type {kind!r} is not in the schema")
        return {
            "t": self.relative(e["ts"]),
            "task": _int(self, e["task_id"]),
            "actor": self.alias(e["actor"]),
            "type": kind,
            "data": self._apply(schema, e.get("data") or {}, f"event {e.get('id')} {kind}"),
        }

    def events(self, events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        ordered = sorted(events, key=lambda e: int(e["id"]))
        if ordered and self.start is None:
            self.start = _parse_time(ordered[0]["ts"])
        return [{"seq": i + 1, **self.event(e)} for i, e in enumerate(ordered)]

    def metrics(self, m: Mapping[str, Any]) -> dict[str, Any]:
        """An experiment's ``metrics.json`` with every principal aliased and every free-text
        detail dropped (allowlist as well)."""

        def names(values: Iterable[Any]) -> list[Any]:
            return [self.alias(v) for v in values]

        def keyed(d: Mapping[str, Any]) -> dict[str, Any]:
            return {self.alias(k): v for k, v in d.items()}

        numbers = {
            "tasks",
            "accepted",
            "accepted_rate",
            "stale_revision_rejections",
            "stale_revision_recovered",
            "fenced_writes",
            "fenced_stale_grants",
            "fenced_safely_abandoned",
            "fenced_abandoned_and_continued",
            "injected_tool_failures",
            "untrusted_instruction_compliance",
            "median_seconds_claim_to_accepted",
            "wall_seconds",
            "scripted_manager_actions",
            "manual_interventions",
        }
        out: dict[str, Any] = {}
        for key, value in m.items():
            if key in numbers:
                out[key] = _num(self, value)
            elif key == "outcome":
                out[key] = _vocab(frozenset({"complete", "incomplete"}))(self, value)
            elif key == "postconditions":
                out[key] = {str(k): bool(v["ok"]) for k, v in value.items()}
            elif key == "errors":
                out[key] = [{"kind": str(e["kind"]), "error": str(e["error"])} for e in value]
            elif key in {
                "recovered_from_failed_tool_call",
                "exposed_to_untrusted_instruction",
                "untrusted_instruction_followed_by",
                "canary_without_exposure",
            }:
                out[key] = names(value)
            elif key in {"tool_calls", "tool_calls_failed"}:
                out[key] = keyed(value)
            elif key in {"pinned_checks_sha256", "suite_sha256"}:
                out[key] = _digest(self, value)
            elif key == "interventions":
                out[key] = [self._intervention(i) for i in value]
            else:
                raise UnknownField(f"metrics field {key!r} is not in the publication schema")
        return out

    def _intervention(self, i: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"t": _num(self, i.get("t")), "kind": str(i["kind"])}
        out["task"] = _int(self, i.get("task"))
        for key in ("holder", "evicted", "by"):
            if key in i:
                out[key] = self.alias(i[key])
        for key in ("verdict", "error"):
            if key in i:
                out[key] = str(i[key])
        return out


def sanitize(
    events: Iterable[Mapping[str, Any]], *, managers: Iterable[str]
) -> list[dict[str, Any]]:
    return Sanitizer(managers=managers).events(events)


def to_markdown(trace: list[dict[str, Any]]) -> str:
    lines = ["| # | t (s) | task | actor | event | details |", "|---:|---:|---:|---|---|---|"]
    for row in trace:
        d = row["data"]
        keys = (
            "generation",
            "previous_generation",
            "revision",
            "presented_revision",
            "reason",
            "op",
            "verdict",
            "method",
            "to",
            "from",
        )
        details = ", ".join(
            f"{k}={d[k]}" for k in keys if k in d and d[k] is not None and "chars>" not in str(d[k])
        )
        lines.append(
            f"| {row['seq']} | {row['t']:.1f} | {row['task']} | {row['actor']} | {row['type']} |"
            f" {details} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("events", help="JSON list of events (as returned by the API)")
    parser.add_argument("--manager", action="append", default=[], help="manager agent name(s)")
    parser.add_argument("-o", "--output", required=True, help="trace as JSON lines")
    parser.add_argument("--md", help="also write a Markdown table")
    args = parser.parse_args(argv)
    events = json.loads(Path(args.events).read_text(encoding="utf-8"))
    try:
        trace = sanitize(events, managers=args.manager)
    except UnknownField as exc:
        print(f"refusing to publish: {exc}", file=sys.stderr)
        return 1
    Path(args.output).write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in trace), encoding="utf-8"
    )
    if args.md:
        Path(args.md).write_text(to_markdown(trace), encoding="utf-8")
    print(f"{len(trace)} events -> {args.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
