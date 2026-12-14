"""The controlled comparison: identical scripts, fencing on and off (item 17)."""

from __future__ import annotations

import io
import random

import pytest

from dispatchboard import cli
from dispatchboard.api import create_app
from dispatchboard.config import Settings
from dispatchboard.errors import NotFound
from dispatchboard.service import DispatchService
from dispatchboard.sim.compare import (
    COLUMNS,
    HarnessError,
    _UnfencedService,
    print_comparison,
    run_comparison,
    run_trial,
)


def test_fencing_on_rejects_every_stale_write_and_off_does_not() -> None:
    result = run_comparison(trials=20, seed=7)
    on, off = result.fenced, result.unfenced
    assert result.fencing_protected
    assert all(on.count(name) == 0 for name, _ in COLUMNS)
    assert len(on.recovered) == 20
    # without fencing: every stale progress and result lands; the stale done only when the
    # sleeper wakes before the rescuer finished (otherwise it is an invalid done -> done)
    assert off.count("stale_progress_accepted") == off.count("stale_artifact_accepted") == 20
    assert 0 < off.count("stale_terminal_accepted") < 20
    assert off.count("wrong_completing_actor") == off.count("stale_terminal_accepted")
    # every unfenced trial ends wrong: either the sleeper's done is the completion, or its
    # result (or progress) overwrote the rescuer's
    assert all(t.corrupted_final_result or t.wrong_completing_actor for t in off.trials)
    assert off.count("corrupted_final_result") > 0
    assert off.recovered == []
    table = result.markdown()
    assert table.splitlines()[0].startswith("| Mode | Trials | Stale progress accepted |")
    assert "| fencing on | 20 | 0 | 0 | 0 | 0 | 0 |" in table


def test_a_trial_that_did_not_run_as_scripted_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(DispatchService, "reap_expired", lambda self, limit=100: [])
    with pytest.raises(HarnessError, match="reaper"):
        run_trial(fencing=True, rng=random.Random(1))


def test_unexpected_errors_are_not_counted_as_rejections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise NotFound("the artifact store is gone")

    monkeypatch.setattr(DispatchService, "add_artifact", broken)
    for fencing in (True, False):
        with pytest.raises(NotFound):
            run_trial(fencing=fencing, rng=random.Random(1))


def test_comparison_is_deterministic() -> None:
    assert run_comparison(trials=5, seed=3).rows() == run_comparison(trials=5, seed=3).rows()


def test_cli_compare_prints_the_table() -> None:
    out = io.StringIO()
    print_comparison(run_comparison(trials=3), out)
    text = out.getvalue()
    assert "fencing off" in text
    assert "fencing rejected every stale write" in text
    assert cli.main(["simulate", "--compare", "--trials", "3", "--color", "never"]) == 0


def test_the_unfenced_switch_is_not_reachable_from_the_board(db_path: str) -> None:
    app = create_app(Settings(db_path=db_path), start_background=False)
    service: DispatchService = app.state.service
    try:
        assert type(service) is DispatchService
        assert service._fencing_enabled is True
        assert _UnfencedService._fencing_enabled is False
        assert not any("fenc" in name for name in vars(Settings()))
    finally:
        service.repo.close()  # the lifespan never ran, so the app did not close its database
