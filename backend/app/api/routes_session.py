"""Live session connect/disconnect/snapshot and history endpoints (SPEC 5.1)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.repositories import clips_repo, sessions_repo
from app.schemas.models import (
    ClipModel,
    ConnectRequest,
    ConnectResponse,
    RawPartModel,
    SessionDetailModel,
    SessionSnapshotModel,
    SessionSummaryModel,
)
from app.services.adapters.base import LiveEndedError, StreamDiscoveryError
from app.services.recorder.runtime import RecordRuntime

router = APIRouter(prefix="/api", tags=["session"])


@router.post("/session/connect", response_model=ConnectResponse)
async def connect_session(body: ConnectRequest, request: Request) -> ConnectResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.connect(body.room_ref, room_name=body.room_name)
    except LiveEndedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except StreamDiscoveryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"连接直播间失败：{exc}") from exc


@router.post("/session/disconnect", response_model=SessionSnapshotModel)
async def disconnect_session(request: Request) -> SessionSnapshotModel:
    rt: RecordRuntime = request.app.state.runtime
    return await rt.disconnect()


@router.get("/session/snapshot", response_model=SessionSnapshotModel)
async def get_session_snapshot(request: Request) -> SessionSnapshotModel:
    rt: RecordRuntime = request.app.state.runtime
    return rt.snapshot()


@router.get("/sessions", response_model=list[SessionSummaryModel])
async def list_sessions(
    request: Request,
    limit: int = 100,
    offset: int = 0,
) -> list[SessionSummaryModel]:
    conn = request.app.state.db.conn
    rows = await sessions_repo.list_sessions(
        conn, limit=max(1, min(500, limit)), offset=max(0, offset)
    )
    return [SessionSummaryModel.model_validate(r) for r in rows]


@router.get("/sessions/{session_id}", response_model=SessionDetailModel)
async def get_session_detail(session_id: str, request: Request) -> SessionDetailModel:
    conn = request.app.state.db.conn
    session = await sessions_repo.get_session(conn, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"未找到录制场次 {session_id}")
    parts = await sessions_repo.list_raw_parts(conn, session_id)
    clips = await clips_repo.list_clips(conn, session_id)
    return SessionDetailModel(
        **session,
        raw_parts=[RawPartModel.model_validate(p) for p in parts],
        clips=[ClipModel.model_validate(c) for c in clips],
    )
