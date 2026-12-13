"""Injectable clock utilities (UTC storage, Asia/Shanghai display)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


class Clock(Protocol):
    """Unified clock abstraction that can be replaced with FakeClock in tests."""

    def now(self) -> datetime:
        """Return the current UTC-aware datetime."""
        ...

    def monotonic(self) -> float:
        """Return a monotonically increasing clock in seconds."""
        ...


class SystemClock:
    """Default production clock backed by system UTC time and monotonic counter."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


class FakeClock:
    """Deterministic clock for unit and integration tests."""

    def __init__(self, initial: datetime | None = None, monotonic_start: float = 0.0) -> None:
        if initial is None:
            self._now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
        else:
            self._now = initial.astimezone(UTC) if initial.tzinfo else initial.replace(tzinfo=UTC)
        self._monotonic = monotonic_start

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        self._monotonic += seconds
        return self._now

    def set_time(self, dt: datetime) -> None:
        self._now = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


_default_clock: Clock = SystemClock()


def get_clock() -> Clock:
    return _default_clock


def set_clock(clock: Clock) -> None:
    global _default_clock
    _default_clock = clock


def format_utc_iso(dt: datetime, *, with_ms: bool = False) -> str:
    """Format a datetime as UTC ISO 8601 ending in 'Z'."""
    utc_dt = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    if with_ms:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(value: str) -> datetime:
    """Parse an ISO 8601 timestamp string into a UTC-aware datetime."""
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def format_shanghai_hms(dt: datetime) -> str:
    """Format a datetime as HH:MM:SS in Asia/Shanghai."""
    utc_dt = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    return utc_dt.astimezone(SHANGHAI_TZ).strftime("%H:%M:%S")
