from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from dispatchboard.clock import FakeClock
from dispatchboard.models import Actor, Role
from dispatchboard.service import DispatchService
from dispatchboard.storage.sqlite import SqliteRepository

MANAGER = Actor("planner", Role.MANAGER)
ALICE = Actor("worker-a", Role.WORKER)
BOB = Actor("worker-b", Role.WORKER)


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def app_log() -> Iterator[list[logging.LogRecord]]:
    """Records of the ``dispatchboard`` loggers, captured on that logger itself.

    The app's own logging setup stops propagation to the root logger (where ``caplog``
    listens), so a capture there would depend on whether an app was created earlier in the
    session. Attaching to the app logger works either way.
    """
    logger = logging.getLogger("dispatchboard")
    handler = _Records()
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "board.db")


@pytest.fixture
def repo(db_path: str) -> Iterator[SqliteRepository]:
    repository = SqliteRepository(db_path)
    yield repository
    repository.close()


@pytest.fixture
def service(repo: SqliteRepository, clock: FakeClock) -> DispatchService:
    return DispatchService(repo, clock, default_ttl=60, min_ttl=1, max_ttl=3600)
