"""Render an :class:`EvalReport` as JSON or Markdown."""

from __future__ import annotations

import json

from .metrics import EvalReport


def _pct(value: float | None) -> str:
    return "–" if value is None else f"{value * 100:.1f}%"


def _num(value: float | None) -> str:
    return "–" if value is None else f"{value:,.1f}"


def to_json(report: EvalReport, indent: int | None = 2) -> str:
    return json.dumps(report.to_dict(), indent=indent, ensure_ascii=False)


def to_markdown(report: EvalReport, title: str = "Agent evaluation report") -> str:
    lines = [f"# {title}", ""]
    span = ""
    if report.first_event_at and report.last_event_at:
        span = f" between {report.first_event_at[:10]} and {report.last_event_at[:10]}"
    lines.append(
        f"{report.tasks:,} tasks and {sum(report.event_totals.values()):,} events{span}"
        f" (last event id {report.last_event_id})."
    )
    lines += [
        "",
        "## Operational metrics (as reported by the workers)",
        "",
        "A worker's own `done` counts here; nobody has checked the work yet.",
        "",
    ]
    header = (
        "| Agent | Claimed | Completed | Completion | First pass | Rework | Blocked |"
        " Median min to done | P90 min to done | Claim conflicts | Fenced writes |"
        " Lease expiries |"
    )
    lines.append(header)
    lines.append("|" + "---|" * 12)
    for m in report.agents:
        lines.append(
            f"| {m.agent} | {m.claimed} | {m.completed} | {_pct(m.completion_rate)} |"
            f" {_pct(m.first_pass_rate)} | {_pct(m.rework_rate)} | {_pct(m.blocked_rate)} |"
            f" {_num(m.median_minutes_to_done)} | {_num(m.p90_minutes_to_done)} |"
            f" {m.claim_conflicts} | {m.fenced_writes} | {m.lease_expiries} |"
        )
    lines += [
        "",
        "## Verified quality (manager reviews and trusted checks)",
        "",
    ]
    if not report.reviews:
        lines.append("No reviews recorded: nothing in this log has been independently verified.")
    else:
        lines.append(
            "| Agent | Done | Reviewed | Accepted | Rejected at review | Accepted rate |"
            " Rejected rate | Rework after acceptance |"
        )
        lines.append("|" + "---|" * 8)
        for m in report.agents:
            if not m.done and not m.reviewed:
                continue
            lines.append(
                f"| {m.agent} | {m.done} | {m.reviewed} | {m.accepted} | {m.rejected_at_review} |"
                f" {_pct(m.accepted_rate)} | {_pct(m.rejected_at_review_rate)} |"
                f" {_pct(m.rework_after_acceptance_rate)} |"
            )
    if report.evidence_checks:
        lines += [
            "",
            "## Evidence-presence checks (not verification)",
            "",
            "These only look at what the worker recorded (an artifact digest, the words of a"
            " summary).",
            "",
            "| Agent | Checked | Passed | Pass rate |",
            "|---|---|---|---|",
        ]
        for m in report.agents:
            if m.evidence_checked:
                lines.append(
                    f"| {m.agent} | {m.evidence_checked} | {m.evidence_passed} |"
                    f" {_pct(m.evidence_pass_rate)} |"
                )
    lines += ["", "## Final status of all tasks", ""]
    lines.append("| Status | Tasks |")
    lines.append("|---|---|")
    for status, count in report.final_status.items():
        lines.append(f"| {status} | {count} |")
    lines += ["", "## Event totals", ""]
    lines.append("| Event | Count |")
    lines.append("|---|---|")
    for kind, count in report.event_totals.items():
        lines.append(f"| {kind} | {count} |")
    lines += ["", "## Notes", ""]
    lines += [f"- {note}" for note in report.notes]
    return "\n".join(lines) + "\n"
