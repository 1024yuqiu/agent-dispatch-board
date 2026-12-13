"""Server settings, read from environment variables (CLI flags override them)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from .auth import TokenRegistry
from .models import ExpiryPolicy

DEFAULT_PORT = 8765
DEFAULT_DB = ".dispatch/board.db"
DEMO_DB = ".dispatch/demo.db"


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def default_port(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    return int(env.get("DISPATCH_PORT") or DEFAULT_PORT)


def default_url(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    return env.get("DISPATCH_URL") or f"http://127.0.0.1:{default_port(env)}"


@dataclass
class Settings:
    db_path: str = DEFAULT_DB
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    expiry_policy: ExpiryPolicy = ExpiryPolicy.REQUEUE
    reaper_interval: float = 2.0
    default_ttl: float = 300.0
    max_ttl: float = 86_400.0
    public_read: bool = False
    demo: bool = False
    demo_live: bool = False
    log_level: str = "INFO"
    sse_poll_interval: float = 0.5
    sse_heartbeat: float = 15.0
    min_ttl: float = 1.0
    tokens: TokenRegistry = field(default_factory=TokenRegistry)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        tokens = TokenRegistry()
        if env.get("DISPATCH_TOKENS_FILE"):
            tokens = TokenRegistry.from_file(env["DISPATCH_TOKENS_FILE"])
        elif env.get("DISPATCH_TOKENS"):
            tokens = TokenRegistry.from_json(env["DISPATCH_TOKENS"])
        return cls(
            db_path=env.get("DISPATCH_DB") or DEFAULT_DB,
            host=env.get("DISPATCH_HOST") or "127.0.0.1",
            port=default_port(env),
            expiry_policy=ExpiryPolicy(env.get("DISPATCH_EXPIRY_POLICY") or "requeue"),
            reaper_interval=float(env.get("DISPATCH_REAPER_INTERVAL") or 2.0),
            default_ttl=float(env.get("DISPATCH_DEFAULT_TTL") or 300.0),
            max_ttl=float(env.get("DISPATCH_MAX_TTL") or 86_400.0),
            public_read=_bool(env.get("DISPATCH_PUBLIC_READ")),
            log_level=(env.get("DISPATCH_LOG_LEVEL") or "INFO").upper(),
            tokens=tokens,
        )
