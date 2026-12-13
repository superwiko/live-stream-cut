"""Simulation-only debug endpoints (registered only when LIVE_CUT_MODE=sim)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.schemas.models import SimDropStreamRequest
from app.services.recorder.runtime import RecordRuntime

router = APIRouter(prefix="/api/sim", tags=["sim"])


@router.post("/drop-stream")
async def sim_drop_stream(body: SimDropStreamRequest, request: Request) -> dict[str, object]:
    rt: RecordRuntime = request.app.state.runtime
    try:
        await rt.simulate_drop(duration_sec=body.duration_sec)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "duration_sec": body.duration_sec}
