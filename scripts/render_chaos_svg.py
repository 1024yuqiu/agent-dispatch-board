"""Record one chaos run as an animated SVG terminal (no dependencies beyond the project).

    uv run python scripts/render_chaos_svg.py --port 18765 --output docs/img/chaos-demo.svg

It starts a private server, runs ``dispatch simulate --scenario chaos`` in-process, and writes
every printed line into an SVG in which each line appears at the moment it was printed. The
animation is plain CSS, so it plays wherever the SVG is shown as an image.
"""

from __future__ import annotations

import argparse
import io
import re
import sys
import time
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dispatchboard.sim.chaos import ChaosConfig, private_server, run_chaos  # noqa: E402

COLORS = {
    "FENCED": "#f87171",
    "CONFLICT": "#fbbf24",
    "FAIL": "#f87171",
    "OK": "#4ade80",
    "ok": "#4ade80",
}
LINE_H = 17
CHAR_W = 7.4
STAMP = re.compile(r"^\+\s*(\d+\.\d+)s")


class TimedOutput(io.StringIO):
    """Remembers when each line was written."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[tuple[float, str]] = []
        self.t0 = time.monotonic()

    def write(self, text: str) -> int:
        for line in text.splitlines():
            self.lines.append((time.monotonic() - self.t0, line))
        return len(text)


def _color(line: str) -> str:
    for word, color in COLORS.items():
        if re.search(rf"\b{word}\b", line):
            return color
    if line.startswith(("chaos scenario", "safety", "scenario", "server event", "all invariants")):
        return "#e5e7eb"
    return "#9ca3af"


def render(lines: list[tuple[float, str]], speedup: float = 1.0, lead: float = 0.4) -> str:
    """The SVG. Its first frame is never empty: the command line is shown from the start, and
    the wait for the private server before the first line of output is cut to ``lead``
    seconds."""
    if len(lines) > 1 and lines[1][0] > lead:
        gap = lines[1][0] - lead
        lines = [lines[0], *((t - gap, text) for t, text in lines[1:])]
    width = int(max(len(text) for _, text in lines) * CHAR_W) + 40
    height = LINE_H * len(lines) + 50
    total = lines[-1][0] / speedup + 6
    out = [
        f"<svg xmlns='http://www.w3.org/2000/svg' width='{width}' height='{height}'"
        f" viewBox='0 0 {width} {height}' role='img' aria-label='chaos scenario run'>",
        "<style>text{font:12.5px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;"
        "white-space:pre;opacity:0;animation:show " + f"{total:.2f}" + "s infinite}"
        "@keyframes show{0%{opacity:0}}</style>",
        f"<rect width='{width}' height='{height}' rx='8' fill='#111827'/>",
        "<circle cx='18' cy='16' r='5' fill='#ef4444'/><circle cx='34' cy='16' r='5'"
        " fill='#f59e0b'/><circle cx='50' cy='16' r='5' fill='#22c55e'/>",
    ]
    for i, (at, text) in enumerate(lines):
        start = at / speedup
        pct = 100 * start / total
        if i == 0:  # visible in every frame, the first one included
            out.append(
                f"<text style='opacity:1;animation:none' x='16' y='44'"
                f" fill='{_color(text)}'>{escape(text)}</text>"
            )
            continue
        out.append(
            f"<style>.l{i}{{animation-name:l{i}}}@keyframes l{i}{{0%,{pct:.2f}%{{opacity:0}}"
            f"{min(pct + 0.01, 100):.2f}%,100%{{opacity:1}}}}</style>"
            f"<text class='l{i}' x='16' y='{44 + i * LINE_H}' fill='{_color(text)}'>"
            f"{escape(text)}</text>"
        )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--output", default=str(ROOT / "docs" / "img" / "chaos-demo.svg"))
    parser.add_argument("--speedup", type=float, default=1.0)
    args = parser.parse_args()
    url = f"http://127.0.0.1:{args.port}"
    out = TimedOutput()
    out.write("$ uv run dispatch simulate --scenario chaos\n")
    with private_server(url, out=io.StringIO()) as live:
        result = run_chaos(ChaosConfig(url=live), out=out)
    lines = [(t, line) for t, line in out.lines if line.strip() or t > 0]
    Path(args.output).write_text(render(lines, args.speedup), encoding="utf-8")
    print(f"wrote {args.output} ({len(lines)} lines, outcome {result.outcome})")
    return 0 if result.outcome == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
