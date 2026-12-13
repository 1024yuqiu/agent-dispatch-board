"""agent-dispatch-board: a shared task queue for AI coding agents, with leases and fencing."""

from importlib.metadata import PackageNotFoundError, version

from .clock import Clock, FakeClock, SystemClock
from .models import Actor, Event, EventType, ExpiryPolicy, Revision, Role, Task, TaskStatus
from .service import DispatchService

try:  # one source: the version in pyproject.toml, as installed
    __version__ = version("agent-dispatch-board")
except PackageNotFoundError:  # pragma: no cover - running from a source tree without install
    __version__ = "0.0.0+unknown"

__all__ = [
    "Actor",
    "Clock",
    "DispatchService",
    "Event",
    "EventType",
    "ExpiryPolicy",
    "FakeClock",
    "Revision",
    "Role",
    "SystemClock",
    "Task",
    "TaskStatus",
    "__version__",
]
