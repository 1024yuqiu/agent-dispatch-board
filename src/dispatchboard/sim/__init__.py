"""Failure simulator: fake agents as separate processes plus an invariant checker."""

from .invariants import Check, all_ok, check_invariants

__all__ = ["Check", "all_ok", "check_invariants"]
