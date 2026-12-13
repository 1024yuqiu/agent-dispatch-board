"""The real-world chart script produces well-formed SVG from the committed aggregate."""

from __future__ import annotations

import importlib.util
import json
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_charts_render(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "charts", ROOT / "scripts" / "real_world_charts.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    written = module.render_all(ROOT / "data" / "real_world_aggregate.json", tmp_path)
    assert len(written) == 4
    for path in written:
        root = ET.fromstring(path.read_text(encoding="utf-8"))
        assert root.tag.endswith("svg")
        assert "Agent A" in path.read_text(encoding="utf-8") or "week" in path.name
    # the committed charts are up to date with the data
    for path in written:
        committed = ROOT / "docs" / "img" / path.name
        assert committed.read_text(encoding="utf-8") == path.read_text(encoding="utf-8")


def test_chart_script_escapes_agent_names(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "charts", ROOT / "scripts" / "real_world_charts.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    data = json.loads((ROOT / "data" / "real_world_aggregate.json").read_text(encoding="utf-8"))
    data["agents"]['<script>alert("x")</script>&'] = data["agents"].pop("A")
    source = tmp_path / "evil.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    for path in module.render_all(source, tmp_path / "out"):
        text = path.read_text(encoding="utf-8")
        ET.fromstring(text)  # still well-formed XML
        assert "<script>" not in text
