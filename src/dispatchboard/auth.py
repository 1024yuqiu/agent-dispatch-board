"""API tokens: each maps to an agent name and a role. Only sha256 digests are stored.

Tokens are random 32-byte secrets, not passwords, so a single fast hash is the right tool: it
cannot be brute-forced and the server finds a token with one dictionary lookup on its digest.
Configuration format::

    {"tokens": [{"agent": "planner", "role": "manager", "sha256": "<64 hex chars>"}]}

It is read from the file named by ``DISPATCH_TOKENS_FILE`` or from ``DISPATCH_TOKENS`` (inline).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import Actor, Role, validate_agent_name

DEMO_MANAGER = "planner"
DEMO_WORKERS = ("kestrel", "tortoise", "gremlin", "metronome", "magpie", "owl")
CHAOS_WORKERS = tuple(f"chaos-{i}" for i in range(1, 9))


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return "dsp_" + secrets.token_urlsafe(32)


def demo_token(agent: str) -> str:
    """Deterministic, obviously fake tokens for demo mode only."""
    return f"demo-{agent}-token-not-secret"


@dataclass(frozen=True, slots=True)
class TokenEntry:
    agent: str
    role: Role
    sha256: str


class TokenRegistry:
    """Token digest -> actor. Each agent name appears once, with one role and one credential.

    Lease ownership is decided by agent name, so two credentials for one name (or one name with
    two roles) would let one process act as another's lease holder; both are rejected. Give each
    agent process its own token.
    """

    def __init__(self, entries: Iterable[TokenEntry] = ()) -> None:
        self._by_hash: dict[str, Actor] = {}
        names: set[str] = set()
        for entry in entries:
            validate_agent_name(entry.agent)
            digest = entry.sha256.lower()
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError(f"token for {entry.agent!r} is not a sha256 hex digest")
            if digest in self._by_hash:
                raise ValueError("the same token hash is configured twice")
            if entry.agent in names:
                raise ValueError(
                    f"agent {entry.agent!r} is configured more than once; give each agent"
                    " exactly one token and one role"
                )
            names.add(entry.agent)
            self._by_hash[digest] = Actor(entry.agent, entry.role)

    def __len__(self) -> int:
        return len(self._by_hash)

    def authenticate(self, token: str | None) -> Actor | None:
        if not token:
            return None
        # A direct lookup on the sha256 of a high-entropy token: the digest reveals nothing
        # about the token, so the lookup's timing does not help an attacker guess one.
        return self._by_hash.get(hash_token(token))

    def agents(self) -> list[Actor]:
        return sorted(self._by_hash.values(), key=lambda a: (a.role.value, a.name))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> TokenRegistry:
        raw = data.get("tokens")
        if not isinstance(raw, list):
            raise ValueError("token config must contain a 'tokens' list")
        entries = []
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("each token entry must be an object")
            entries.append(
                TokenEntry(
                    agent=str(item["agent"]),
                    role=Role(str(item["role"])),
                    sha256=str(item["sha256"]),
                )
            )
        return cls(entries)

    @classmethod
    def from_json(cls, text: str) -> TokenRegistry:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("token config must be a JSON object")
        return cls.from_mapping(data)

    @classmethod
    def from_file(cls, path: str | Path) -> TokenRegistry:
        return cls.from_json(Path(path).read_text(encoding="utf-8"))

    @classmethod
    def demo(cls) -> TokenRegistry:
        entries = [TokenEntry(DEMO_MANAGER, Role.MANAGER, hash_token(demo_token(DEMO_MANAGER)))]
        entries += [
            TokenEntry(name, Role.WORKER, hash_token(demo_token(name)))
            for name in (*DEMO_WORKERS, *CHAOS_WORKERS)
        ]
        return cls(entries)


def demo_token_table() -> list[tuple[str, str, str]]:
    """``(agent, role, token)`` rows printed by ``dispatch serve --demo``."""
    rows = [(DEMO_MANAGER, Role.MANAGER.value, demo_token(DEMO_MANAGER))]
    rows += [(name, Role.WORKER.value, demo_token(name)) for name in DEMO_WORKERS]
    rows.append(("chaos-1..chaos-8", Role.WORKER.value, demo_token("chaos-N")))
    return rows


def config_entry(agent: str, role: Role, token: str) -> dict[str, str]:
    validate_agent_name(agent)
    return {"agent": agent, "role": role.value, "sha256": hash_token(token)}
