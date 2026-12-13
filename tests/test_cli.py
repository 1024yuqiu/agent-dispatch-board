"""The dispatch CLI: offline commands and API commands against an in-process board."""

from __future__ import annotations

import io
import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dispatchboard import cli
from dispatchboard.api import create_app
from dispatchboard.auth import TokenRegistry, demo_token
from dispatchboard.client import DispatchClient
from dispatchboard.config import Settings
from dispatchboard.sim.chaos import ChaosResult
from dispatchboard.sim.invariants import Check


def test_token_commands(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.main(["token", "new", "--agent", "builder", "--role", "manager"]) == 0
    out = capsys.readouterr().out
    token_file = tmp_path / "builder.token"
    token = token_file.read_text(encoding="utf-8").strip()
    assert token not in out  # the CLI never prints a token
    if os.name != "nt":
        assert token_file.stat().st_mode & 0o077 == 0  # readable by its owner only
    entry = json.loads(out.strip().splitlines()[-1])
    assert cli.main(["token", "new", "--agent", "builder"]) == cli.EXIT_USAGE  # never overwritten
    assert entry["agent"] == "builder"
    assert entry["role"] == "manager"
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    assert cli.main(["token", "hash"]) == 0
    assert capsys.readouterr().out.strip() == entry["sha256"]
    registry = TokenRegistry.from_mapping({"tokens": [entry]})
    actor = registry.authenticate(token)
    assert actor is not None
    assert actor.name == "builder"


def test_seed_then_eval(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = str(tmp_path / "demo.db")
    assert cli.main(["seed", "--tasks", "60", "--seed", "3", "--db", db]) == 0
    assert "seeded 60 tasks" in capsys.readouterr().out
    # refuses to overwrite without --reset
    assert cli.main(["seed", "--tasks", "10", "--db", db]) == 1
    assert "--reset" in capsys.readouterr().err
    assert cli.main(["seed", "--tasks", "40", "--seed", "3", "--db", db, "--reset"]) == 0
    capsys.readouterr()

    assert cli.main(["eval", "--format", "md", "--db", db]) == 0
    md = capsys.readouterr().out
    assert md.startswith("# Agent evaluation report")
    assert "40 tasks" in md
    assert "| kestrel |" in md or "| tortoise |" in md
    assert cli.main(["eval", "--db", db]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["tasks"] == 40
    out_file = tmp_path / "report.md"
    assert cli.main(["eval", "--format", "md", "--db", db, "-o", str(out_file)]) == 0
    assert out_file.read_text(encoding="utf-8").startswith("# Agent evaluation report")


@pytest.fixture
def board(db_path: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    app = create_app(Settings(db_path=db_path, tokens=TokenRegistry.demo()), start_background=False)
    with TestClient(app) as http:

        def fake_client(args: object) -> DispatchClient:
            token = getattr(args, "token", None)
            return DispatchClient("", token, http=http)

        monkeypatch.setattr(cli, "_client", fake_client)
        yield http


def run(args: list[str], agent: str) -> int:
    return cli.main([*args, "--token", demo_token(agent)])


def test_api_commands(board: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        run(
            ["create", "--title", "Tidy the README", "--body", "short", "--label", "docs"],
            "planner",
        )
        == 0
    )
    assert "Tidy the README" in capsys.readouterr().out
    assert run(["whoami", "--json"], "kestrel") == 0
    assert json.loads(capsys.readouterr().out)["agent"] == "kestrel"
    assert run(["claim", "1", "--ttl", "60", "--json"], "kestrel") == 0
    assert json.loads(capsys.readouterr().out)["generation"] == 1
    assert run(["claim", "1"], "owl") == cli.EXIT_CONFLICT
    assert "held by other" in capsys.readouterr().err
    for cmd in (
        ["progress", "1", "--gen", "1", "--percent", "30", "--message", "half"],
        ["renew", "1", "--gen", "1", "--ttl", "60"],
        ["note", "1", "--gen", "1", "--text", "hi"],
        ["artifact", "1", "--gen", "1", "--name", "diff", "--uri", "artifact://diff"],
        ["block", "1", "--gen", "1", "--message", "question"],
        ["unblock", "1", "--gen", "1"],
    ):
        assert run(cmd, "kestrel") == 0, cmd
    capsys.readouterr()
    assert run(["done", "1", "--gen", "0", "--revision", "1"], "kestrel") == cli.EXIT_CONFLICT
    assert "fenced" in capsys.readouterr().err
    assert run(["done", "1", "--gen", "1", "--revision", "1", "--message", "ok"], "kestrel") == 0
    assert run(["list", "--status", "done"], "owl") == 0
    out = capsys.readouterr().out
    assert "#1" in out
    assert "(1 of 1)" in out
    assert run(["show", "1"], "owl") == 0
    assert "fence_rejected" in capsys.readouterr().out
    assert run(["revise", "1", "--body", "longer now", "--reopen"], "planner") == 1  # 428
    headers = {"Authorization": f"Bearer {demo_token('owl')}"}
    completion = str(board.get("/api/tasks/1", headers=headers).json()["completion_event_id"])
    assert (
        run(
            ["revise", "1", "--body", "longer now", "--reopen", "--completion", completion],
            "planner",
        )
        == 0
    )
    capsys.readouterr()
    assert run(["claim", "1"], "owl") == 0
    assert run(["release", "1", "--gen", "2", "--reason", "later"], "owl") == 0
    assert run(["force", "1", "--reason", "assign", "--agent", "magpie"], "planner") == 0
    assert run(["fail", "1", "--gen", "3", "--revision", "2", "--message", "nope"], "magpie") == 0
    assert run(["metrics"], "planner") == 0
    capsys.readouterr()
    assert run(["create", "--title", "x"], "kestrel") == 1
    assert "403" in capsys.readouterr().err


def test_api_command_without_server(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["list", "--url", "http://127.0.0.1:9", "--token", "x"]) == 1
    assert "cannot reach" in capsys.readouterr().err


def test_simulate_exit_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeServer:
        def __enter__(self) -> str:
            return "http://127.0.0.1:9"

        def __exit__(self, *exc: object) -> None:
            return None

    outcomes = {
        "ok": ChaosResult([Check("x", True, "")], [Check("p", True, "")], [], {"fenced": 2}, [1]),
        "broken": ChaosResult([Check("x", False, "bad")], [Check("p", True, "")], [], {}, [1]),
        "incomplete": ChaosResult([Check("x", True, "")], [Check("p", False, "")], [], {}, [1]),
    }
    monkeypatch.setattr("dispatchboard.sim.chaos.ensure_server", lambda url, spawn: FakeServer())
    for name, expected in (("ok", 0), ("broken", 1), ("incomplete", cli.EXIT_INCOMPLETE)):
        monkeypatch.setattr("dispatchboard.sim.chaos.run_chaos", lambda cfg, r=outcomes[name]: r)
        assert cli.main(["simulate", "--scenario", "chaos", "--color", "never"]) == expected


def test_simulate_without_server(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["simulate", "--url", "http://127.0.0.1:9", "--no-spawn"]) == 1
    assert "no dispatch server" in capsys.readouterr().err


def test_parser_requires_a_command() -> None:
    with pytest.raises(SystemExit):
        cli.main([])
