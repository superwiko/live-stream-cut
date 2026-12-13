"""ULID generator helper for entity primary keys (SPEC 3)."""

from __future__ import annotations

from ulid import ULID


def new_id(prefix: str = "") -> str:
    """Return a new ULID string with an optional readable prefix."""
    token = str(ULID())
    return f"{prefix}_{token}" if prefix else token
