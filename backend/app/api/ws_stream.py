"""WebSocket /ws/stream: binary FLV fan-out for mpegts.js (SPEC 5.2)."""

from __future__ import annotations

import asyncio
import contextlib

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.services.recorder.runtime import RecordRuntime

router = APIRouter(tags=["ws"])


@router.websocket("/ws/stream")
async def ws_stream(websocket: WebSocket) -> None:
    await websocket.accept()
    rt: RecordRuntime = websocket.app.state.runtime

    async def _pump() -> None:
        async for chunk in rt.stream_hub.subscribe():
            await websocket.send_bytes(chunk)

    async def _wait_disconnect() -> None:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                return

    pump_task = asyncio.create_task(_pump())
    disc_task = asyncio.create_task(_wait_disconnect())
    try:
        await asyncio.wait({pump_task, disc_task}, return_when=asyncio.FIRST_COMPLETED)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        for t in (pump_task, disc_task):
            if not t.done():
                t.cancel()
        for t in (pump_task, disc_task):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
