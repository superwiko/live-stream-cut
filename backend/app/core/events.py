"""In-process publish/subscribe event bus for /ws/console and internal listeners."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from pydantic import BaseModel

from app.core.clock import Clock, format_utc_iso, get_clock


class EventFrame(BaseModel):
    """Canonical WS / internal event envelope matching SPEC 5.2."""

    type: str
    seq: int
    ts: str
    data: dict[str, Any]


class EventBus:
    """Async pub/sub hub assigning monotonically increasing sequence numbers."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock
        self._seq: int = 0
        self._subscribers: set[asyncio.Queue[EventFrame]] = set()

    @property
    def current_seq(self) -> int:
        return self._seq

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def publish(self, event_type: str, data: dict[str, Any]) -> EventFrame:
        """Publish an event to all active subscribers without blocking."""
        self._seq += 1
        clock = self._clock or get_clock()
        frame = EventFrame(
            type=event_type,
            seq=self._seq,
            ts=format_utc_iso(clock.now(), with_ms=True),
            data=data,
        )
        for queue in tuple(self._subscribers):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(frame)
        return frame

    @asynccontextmanager
    async def subscribe(self, maxsize: int = 256) -> AsyncIterator[asyncio.Queue[EventFrame]]:
        """Register a subscriber queue and cleanly remove it on exit."""
        queue: asyncio.Queue[EventFrame] = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)
