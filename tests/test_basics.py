"""Clock, auth, config and client helpers."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from dispatchboard.auth import (
    TokenEntry,
    TokenRegistry,
    config_entry,
    demo_token,
    demo_token_table,
    hash_token,
)
from dispatchboard.client import (
    ApiError,
    AuthError,
    ConflictError,
    DispatchClient,
    NotFoundError,
)
from dispatchboard.clock import FakeClock, SystemClock, ensure_utc, from_iso, to_iso
from dispatchboard.config import Settings, default_url
from dispatchboard.models import ExpiryPolicy, Role, validate_agent_name


def test_fake_clock() -> None:
    clock = FakeClock(datetime(2025, 1, 1, tzinfo=UTC))
    assert clock.advance(90) == datetime(2025, 1, 1, 0, 1, 30, tzinfo=UTC)
    with pytest.raises(ValueError, match="backwards"):
        clock.advance(-1)
    with pytest.raises(ValueError, match="backwards"):
        clock.set(datetime(2024, 1, 1, tzinfo=UTC))
    clock.set(datetime(2025, 6, 1, tzinfo=UTC))
    assert clock.now().month == 6
    assert SystemClock().now().tzinfo is not None


def test_iso_round_trip_and_ordering() -> None:
    a = datetime(2025, 1, 1, 9, 0, 0, 5, tzinfo=UTC)
    b = a + timedelta(microseconds=10)
    assert from_iso(to_iso(a)) == a
    assert to_iso(a) < to_iso(b)
    assert to_iso(a).endswith("Z")
    assert from_iso("2025-01-01T09:00:00") == datetime(2025, 1, 1, 9, tzinfo=UTC)
    with pytest.raises(ValueError, match="naive"):
        ensure_utc(datetime(2025, 1, 1))


def test_agent_names() -> None:
    assert validate_agent_name("worker-1.b_c") == "worker-1.b_c"
    for bad in ("", "Upper", "has space", "x" * 65, "system", "reaper"):
        with pytest.raises(ValueError, match="agent name"):
            validate_agent_name(bad)


def test_token_registry(tmp_path: Path) -> None:
    entry = config_entry("builder", Role.WORKER, "secret-1")
    assert entry["sha256"] == hash_token("secret-1")
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"tokens": [entry]}), encoding="utf-8")
    registry = TokenRegistry.from_file(path)
    assert len(registry) == 1
    assert registry.authenticate("secret-1") is not None
    assert registry.authenticate("secret-2") is None
    assert registry.authenticate(None) is None
    assert registry.agents()[0].name == "builder"
    with pytest.raises(ValueError, match="sha256"):
        TokenRegistry([TokenEntry("x", Role.WORKER, "nothex")])
    with pytest.raises(ValueError, match="twice"):
        TokenRegistry(
            [TokenEntry("x", Role.WORKER, "a" * 64), TokenEntry("y", Role.WORKER, "a" * 64)]
        )
    with pytest.raises(ValueError, match="tokens"):
        TokenRegistry.from_mapping({})
    with pytest.raises(ValueError, match="object"):
        TokenRegistry.from_mapping({"tokens": ["x"]})
    with pytest.raises(ValueError, match="JSON object"):
        TokenRegistry.from_json("[]")


def test_demo_tokens_are_obviously_fake() -> None:
    registry = TokenRegistry.demo()
    for agent, _, token in demo_token_table()[:-1]:
        assert "not-secret" in token
        actor = registry.authenticate(token)
        assert actor is not None
        assert actor.name == agent
    planner = registry.authenticate(demo_token("planner"))
    assert planner is not None
    assert planner.is_manager
    assert registry.authenticate(demo_token("chaos-3")) is not None


def test_settings_from_env(tmp_path: Path) -> None:
    entry = config_entry("builder", Role.MANAGER, "s3")
    env = {
        "DISPATCH_DB": str(tmp_path / "x.db"),
        "DISPATCH_PORT": "9999",
        "DISPATCH_EXPIRY_POLICY": "block",
        "DISPATCH_REAPER_INTERVAL": "0.5",
        "DISPATCH_PUBLIC_READ": "yes",
        "DISPATCH_TOKENS": json.dumps({"tokens": [entry]}),
    }
    settings = Settings.from_env(env)
    assert settings.port == 9999
    assert settings.expiry_policy is ExpiryPolicy.BLOCK
    assert settings.public_read is True
    assert settings.reaper_interval == 0.5
    assert len(settings.tokens) == 1
    file = tmp_path / "t.json"
    file.write_text(json.dumps({"tokens": [entry]}), encoding="utf-8")
    assert len(Settings.from_env({"DISPATCH_TOKENS_FILE": str(file)}).tokens) == 1
    assert Settings.from_env({}).public_read is False
    assert default_url({"DISPATCH_PORT": "18000"}) == "http://127.0.0.1:18000"
    assert default_url({"DISPATCH_URL": "http://example.invalid"}) == "http://example.invalid"


def _client_for(
    status: int, body: object, content_type: str = "application/json"
) -> DispatchClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer t"
        if isinstance(body, str):
            return httpx.Response(status, text=body, headers={"content-type": content_type})
        return httpx.Response(status, json=body)

    return DispatchClient("http://board.invalid", "t", transport=httpx.MockTransport(handler))


def test_client_error_mapping() -> None:
    cases: list[tuple[int, object, type[ApiError]]] = [
        (401, {"title": "Unauthorized", "detail": "no"}, AuthError),
        (403, {"title": "Forbidden"}, AuthError),
        (404, {"title": "Not found"}, NotFoundError),
        (409, {"type": "/problems/fence-rejected", "reason": "stale_generation"}, ConflictError),
        (500, "boom", ApiError),
        (502, ["unexpected"], ApiError),
    ]
    for status, body, expected in cases:
        with _client_for(status, body) as c, pytest.raises(expected) as info:
            c.health()
        assert info.value.status == status
    with _client_for(409, {"type": "/problems/fence-rejected", "reason": "stale_generation"}) as c:
        with pytest.raises(ConflictError) as conflict:
            c.complete(1, 1, revision=1)
        assert conflict.value.fenced
        assert conflict.value.reason == "stale_generation"
        assert conflict.value.slug == "fence-rejected"
    with _client_for(200, {"status": "ok"}) as c:
        assert c.health() == {"status": "ok"}
        assert c.ready() == {"status": "ok"}
