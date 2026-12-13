"""Token registry rules: one agent, one credential (S2); direct digest lookup (D4)."""

from __future__ import annotations

import hmac

import pytest

from dispatchboard.auth import TokenEntry, TokenRegistry, hash_token
from dispatchboard.models import Role


def test_one_agent_one_credential() -> None:
    with pytest.raises(ValueError, match="more than once"):
        TokenRegistry(
            [
                TokenEntry("builder", Role.WORKER, hash_token("one")),
                TokenEntry("builder", Role.WORKER, hash_token("two")),
            ]
        )
    with pytest.raises(ValueError, match="more than once"):
        TokenRegistry(
            [
                TokenEntry("builder", Role.WORKER, hash_token("one")),
                TokenEntry("builder", Role.MANAGER, hash_token("two")),
            ]
        )


def test_authentication_is_a_direct_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    real = hmac.compare_digest

    def counting(a: object, b: object) -> bool:
        nonlocal calls
        calls += 1
        return real(a, b)  # type: ignore[arg-type]

    monkeypatch.setattr(hmac, "compare_digest", counting)
    registry = TokenRegistry(
        TokenEntry(f"agent-{i}", Role.WORKER, hash_token(f"tok-{i}")) for i in range(500)
    )
    actor = registry.authenticate("tok-499")
    assert actor is not None
    assert actor.name == "agent-499"
    assert registry.authenticate("nope") is None
    assert calls == 0  # no scan over the entries
