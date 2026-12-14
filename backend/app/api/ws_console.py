"""WebSocket /ws/console: init_snapshot + incremental seq frames, ping/pong (SPEC 5.2)."""

from __future__ import annotations

import asyncio
import contextlib
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.clock import format_utc_iso
from app.core.security import validate_local_websocket
from app.services.recorder.runtime import RecordRuntime

router = APIRouter(tags=["ws"])


@router.websocket("/ws/console")
async def ws_console(websocket: WebSocket) -> None:
    reject_reason = validate_local_websocket(websocket)
    if reject_reason is not None:
        await websocket.close(code=1008, reason=reject_reason)
        return
    await websocket.accept()
    rt: RecordRuntime = websocket.app.state.runtime
    events = rt.events

    async with events.subscribe(maxsize=512) as queue:
        init = {
            "type": "init_snapshot",
            "seq": events.current_seq,
            "ts": format_utc_iso(rt.clock.now(), with_ms=True),
            "data": rt.snapshot().model_dump(mode="json"),
        }
        await websocket.send_text(json.dumps(init, ensure_ascii=False))

        async def _pump() -> None:
            while True:
                frame = await queue.get()
                await websocket.send_text(frame.model_dump_json())

        sender = asyncio.create_task(_pump())
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "ping":
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "pong",
                                "seq": events.current_seq,
                                "ts": format_utc_iso(rt.clock.now(), with_ms=True),
                                "data": {},
                            }
                        )
                    )
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            sender.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sender
