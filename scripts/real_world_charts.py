"""Render the anonymized production aggregate as standalone SVG charts (no dependencies).

python scripts/real_world_charts.py [--data data/real_world_aggregate.json] [--out docs/img]
"""

from __future__ import annotations

import argparse
import json
import math
from html import escape
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FAMILY = "font-family='system-ui, -apple-system, Segoe UI, Roboto, sans-serif'"
FONT = FAMILY + " font-size='12'"
COLORS = {
    "done": "#16a34a",
    "failed": "#dc2626",
    "blocked": "#d97706",
    "running": "#2563eb",
    "none": "#94a3b8",
    "median": "#06b6d4",
    "p90": "#a855f7",
    "fence": "#dc2626",
    "claim": "#d97706",
    "expire": "#9333ea",
    "reopen": "#2563eb",
    "bar": "#6366f1",
}


def _svg(width: int, height: int, title: str, body: list[str]) -> str:
    return "\n".join(
        [
            f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {width} {height}'"
            f" width='{width}' height='{height}' role='img' aria-label='{escape(title)}'>",
            f"<rect width='{width}' height='{height}' fill='#ffffff'/>",
            f"<text x='16' y='24' {FAMILY} font-size='15' font-weight='600' fill='#1c2030'>"
            f"{escape(title)}</text>",
            *body,
            "</svg>",
            "",
        ]
    )


def _legend(items: list[tuple[str, str]], x: int, y: int) -> list[str]:
    out = []
    for label, color in items:
        out.append(f"<rect x='{x}' y='{y - 9}' width='10' height='10' rx='2' fill='{color}'/>")
        out.append(f"<text x='{x + 14}' y='{y}' {FONT} fill='#475069'>{escape(label)}</text>")
        x += 14 + 7 * len(label) + 18
    return out


def final_status_chart(data: dict[str, Any]) -> str:
    agents = data["agents"]
    keys = [
        ("final_done", "done"),
        ("final_failed", "failed"),
        ("final_blocked", "blocked"),
        ("final_running", "running"),
        ("final_None", "none"),
    ]
    width, left, row = 760, 90, 30
    height = 70 + row * len(agents) + 30
    total_max = max(a["tasks"] for a in agents.values())
    plot = width - left - 80
    body: list[str] = []
    for i, (name, a) in enumerate(sorted(agents.items())):
        y = 50 + i * row
        body.append(
            f"<text x='{left - 10}' y='{y + 15}' text-anchor='end' {FONT} fill='#1c2030'>"
            f"Agent {escape(name)}</text>"
        )
        x = float(left)
        for key, color_key in keys:
            value = a.get(key, 0)
            if not value:
                continue
            w = value / total_max * plot
            body.append(
                f"<rect x='{x:.1f}' y='{y}' width='{w:.1f}' height='20' "
                f"fill='{COLORS[color_key]}'><title>{key}: {value}</title></rect>"
            )
            x += w
        body.append(f"<text x='{x + 6:.1f}' y='{y + 15}' {FONT} fill='#475069'>{a['tasks']}</text>")
    body += _legend(
        [
            ("done", COLORS["done"]),
            ("failed", COLORS["failed"]),
            ("blocked", COLORS["blocked"]),
            ("running", COLORS["running"]),
            ("no status event", COLORS["none"]),
        ],
        left,
        height - 14,
    )
    return _svg(width, height, "Tasks per agent by last status seen (9 weeks)", body)


def time_to_done_chart(data: dict[str, Any]) -> str:
    agents = data["agents"]
    width, left, row = 760, 90, 40
    height = 70 + row * len(agents) + 40
    lo, hi = 1.0, 10_000.0  # log scale, minutes
    plot = width - left - 90

    def xpos(v: float) -> float:
        return (
            left
            + (math.log10(max(v, lo)) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * plot
        )

    body: list[str] = []
    for tick, label in (
        (1, "1 min"),
        (10, "10 min"),
        (60, "1 h"),
        (600, "10 h"),
        (1440, "1 day"),
        (10_000, "~1 week"),
    ):
        x = xpos(tick)
        body.append(
            f"<line x1='{x:.1f}' x2='{x:.1f}' y1='44' y2='{height - 36}' stroke='#e3e6ef'/>"
        )
        body.append(
            f"<text x='{x:.1f}' y='{height - 22}' text-anchor='middle' {FONT} "
            f"fill='#687089'>{label}</text>"
        )
    for i, (name, a) in enumerate(sorted(agents.items())):
        y = 50 + i * row
        body.append(
            f"<text x='{left - 10}' y='{y + 17}' text-anchor='end' {FONT} fill='#1c2030'>"
            f"Agent {escape(name)}</text>"
        )
        for j, (key, color) in enumerate(
            (("median_min_to_done", COLORS["median"]), ("p90_min_to_done", COLORS["p90"]))
        ):
            value = float(a[key])
            w = xpos(value) - left
            body.append(
                f"<rect x='{left}' y='{y + j * 13}' width='{w:.1f}' height='11' rx='2' "
                f"fill='{color}'/>"
            )
            body.append(
                f"<text x='{left + w + 5:.1f}' y='{y + j * 13 + 10}' {FONT} "
                f"fill='#475069'>{value:g} min</text>"
            )
    body += _legend([("median", COLORS["median"]), ("p90", COLORS["p90"])], left, height - 4)
    return _svg(width, height, "Minutes from creation to done (log scale, wall clock)", body)


def weekly_chart(data: dict[str, Any]) -> str:
    weeks = data["weekly_created"]
    width, height, left, bottom = 760, 280, 50, 40
    plot_w, plot_h = width - left - 20, height - 60 - bottom
    top = max(v for _, v in weeks)
    bar = plot_w / len(weeks)
    body: list[str] = []
    for i, (label, value) in enumerate(weeks):
        h = value / top * plot_h
        x = left + i * bar + bar * 0.15
        y = 50 + plot_h - h
        body.append(
            f"<rect x='{x:.1f}' y='{y:.1f}' width='{bar * 0.7:.1f}' height='{h:.1f}' "
            f"rx='3' fill='{COLORS['bar']}'/>"
        )
        body.append(
            f"<text x='{x + bar * 0.35:.1f}' y='{y - 5:.1f}' text-anchor='middle' {FONT} "
            f"fill='#475069'>{value}</text>"
        )
        body.append(
            f"<text x='{x + bar * 0.35:.1f}' y='{height - 18}' text-anchor='middle' "
            f"{FONT} fill='#687089'>{escape(label)}</text>"
        )
    total = sum(v for _, v in weeks)
    return _svg(width, height, f"Tasks created per week ({total:,} total)", body)


def safety_chart(data: dict[str, Any]) -> str:
    agents = data["agents"]
    keys = [
        ("fence_reject", "fenced writes", COLORS["fence"]),
        ("claim_reject", "rejected claims", COLORS["claim"]),
        ("expire", "lease expiries", COLORS["expire"]),
        ("reopened", "reopened from done", COLORS["reopen"]),
    ]
    width, left, row = 760, 90, 58
    height = 70 + row * len(agents) + 30
    top = max(a.get(k, 0) for a in agents.values() for k, _, _ in keys) or 1
    plot = width - left - 60
    body: list[str] = []
    for i, (name, a) in enumerate(sorted(agents.items())):
        y = 50 + i * row
        body.append(
            f"<text x='{left - 10}' y='{y + 26}' text-anchor='end' {FONT} fill='#1c2030'>"
            f"Agent {escape(name)}</text>"
        )
        for j, (key, _, color) in enumerate(keys):
            value = a.get(key, 0)
            w = value / top * plot
            body.append(
                f"<rect x='{left}' y='{y + j * 12}' width='{w:.1f}' height='10' rx='2' "
                f"fill='{color}'/>"
            )
            body.append(
                f"<text x='{left + w + 4:.1f}' y='{y + j * 12 + 9}' {FAMILY} "
                f"fill='#475069' font-size='10'>{value}</text>"
            )
    body += _legend([(label, color) for _, label, color in keys], left, height - 12)
    return _svg(width, height, "Safety events per agent (counts over 9 weeks)", body)


CHARTS = {
    "real-world-final-status.svg": final_status_chart,
    "real-world-time-to-done.svg": time_to_done_chart,
    "real-world-weekly.svg": weekly_chart,
    "real-world-safety.svg": safety_chart,
}


def render_all(data_path: Path, out_dir: Path) -> list[Path]:
    data = json.loads(data_path.read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, fn in CHARTS.items():
        path = out_dir / name
        path.write_text(fn(data), encoding="utf-8", newline="\n")
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=ROOT / "data" / "real_world_aggregate.json")
    parser.add_argument("--out", type=Path, default=ROOT / "docs" / "img")
    args = parser.parse_args(argv)
    for path in render_all(args.data, args.out):
        print(f"wrote {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
