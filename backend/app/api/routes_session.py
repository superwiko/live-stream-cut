"""Live session connect/disconnect/record/cut/snapshot and history endpoints (SPEC 5.1)."""

from __future__ import annotations

import asyncio
import logging
import platform

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from app.repositories import clips_repo, sessions_repo
from app.schemas.models import (
    ClipModel,
    ConnectRequest,
    ConnectResponse,
    MarkModel,
    OkResponse,
    PurgeRawResponse,
    RawPartModel,
    RecordStartResponse,
    RecordStopRequest,
    RecordStopResponse,
    ResetCursorResponse,
    SessionDetailModel,
    SessionFilmstripResponseModel,
    SessionMarkCreateRequest,
    SessionPreviewInfoModel,
    SessionSnapshotModel,
    SessionSummaryModel,
    SubtitleDetailModel,
    SubtitleFormat,
)
from app.services.adapters.base import LiveEndedError, StreamDiscoveryError
from app.services.media.preview import PreviewMediaError
from app.services.recorder.runtime import (
    ClipTooShortError,
    InsufficientDiskSpaceError,
    PathSecurityError,
    RecorderStateError,
    RecordRuntime,
    ResourceNotFoundError,
)

log = logging.getLogger("routes_session")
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
        log.warning("Failed to connect live session (%s): %s", body.room_ref, exc)
        raise HTTPException(status_code=500, detail="连接直播间失败，请稍后重试") from exc


@router.post("/session/disconnect", response_model=SessionSnapshotModel)
async def disconnect_session(request: Request) -> SessionSnapshotModel:
    rt: RecordRuntime = request.app.state.runtime
    return await rt.disconnect()


@router.get("/session/snapshot", response_model=SessionSnapshotModel)
async def get_session_snapshot(request: Request) -> SessionSnapshotModel:
    rt: RecordRuntime = request.app.state.runtime
    return rt.snapshot()


@router.post("/session/record/start", response_model=RecordStartResponse)
async def start_recording(request: Request) -> RecordStartResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.start_record()
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except InsufficientDiskSpaceError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/session/record/stop", response_model=RecordStopResponse)
async def stop_recording(
    request: Request,
    body: RecordStopRequest | None = Body(default=None),
) -> RecordStopResponse:
    rt: RecordRuntime = request.app.state.runtime
    export_tail = body.export_tail if body is not None else None
    try:
        return await rt.stop_record(export_tail=export_tail)
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/session/cut", response_model=ClipModel)
async def cut_clip(request: Request) -> ClipModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.cut()
    except ClipTooShortError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/session/reset-cursor", response_model=ResetCursorResponse)
async def reset_cursor(request: Request) -> ResetCursorResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.reset_cursor()
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/session/mark", response_model=MarkModel)
async def create_active_session_mark(
    request: Request,
    body: SessionMarkCreateRequest | None = Body(default=None),
) -> MarkModel:
    rt: RecordRuntime = request.app.state.runtime
    ts_ms = body.ts_ms if body is not None else None
    try:
        return await rt.add_mark(session_id=None, ts_ms=ts_ms)
    except (ClipTooShortError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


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
    rt: RecordRuntime = request.app.state.runtime
    session = await sessions_repo.get_session(conn, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"未找到录制场次 {session_id}")
    parts = await sessions_repo.list_raw_parts(conn, session_id)
    clips = await clips_repo.list_clips(conn, session_id)
    marks = await rt.list_session_marks(session_id)
    return SessionDetailModel(
        **session,
        raw_parts=[RawPartModel.model_validate(p) for p in parts],
        clips=[ClipModel.model_validate(c) for c in clips],
        marks=marks,
    )


@router.post("/sessions/{session_id}/marks", response_model=MarkModel)
async def create_session_mark(
    session_id: str,
    request: Request,
    body: SessionMarkCreateRequest | None = Body(default=None),
) -> MarkModel:
    rt: RecordRuntime = request.app.state.runtime
    ts_ms = body.ts_ms if body is not None else None
    try:
        return await rt.add_mark(session_id=session_id, ts_ms=ts_ms)
    except (ClipTooShortError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete("/sessions/{session_id}/marks/{mark_id}", response_model=OkResponse)
async def delete_session_mark(
    session_id: str,
    mark_id: str,
    request: Request,
) -> OkResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        await rt.delete_mark(session_id, mark_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return OkResponse(ok=True)


@router.post("/sessions/{session_id}/preview/prepare", response_model=SessionPreviewInfoModel)
async def prepare_session_preview(
    session_id: str,
    request: Request,
) -> SessionPreviewInfoModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.prepare_session_preview(session_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PreviewMediaError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/preview/media")
async def get_session_preview_media(session_id: str, request: Request) -> FileResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        mp4_path = await rt.resolve_session_preview_media(session_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PreviewMediaError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return FileResponse(path=mp4_path, media_type="video/mp4")


@router.get(
    "/sessions/{session_id}/preview/filmstrip",
    response_model=SessionFilmstripResponseModel,
)
async def get_session_preview_filmstrip(
    session_id: str,
    request: Request,
    count: int = Query(default=16, ge=4, le=32),
) -> SessionFilmstripResponseModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.get_session_filmstrip(session_id, count=count)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PreviewMediaError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/preview/thumbs/{file_name}")
async def get_session_preview_thumb(
    session_id: str,
    file_name: str,
    request: Request,
) -> FileResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        thumb_path = await rt.resolve_session_preview_thumb(session_id, file_name)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    return FileResponse(
        path=thumb_path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/sessions/{session_id}/preview/frame")
async def get_session_preview_frame(
    session_id: str,
    request: Request,
    ts_ms: int = Query(ge=0),
) -> Response:
    rt: RecordRuntime = request.app.state.runtime
    try:
        jpeg_bytes = await rt.extract_session_preview_frame(session_id, ts_ms=ts_ms)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PreviewMediaError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return Response(
        content=jpeg_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/sessions/{session_id}/open-dir", response_model=OkResponse)
async def open_session_dir(session_id: str, request: Request) -> OkResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        target_dir = await rt.resolve_session_directory(session_id)
    except (ResourceNotFoundError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    if platform.system() != "Darwin":
        raise HTTPException(status_code=501, detail="当前系统不支持 Finder 打开目录")

    proc = await asyncio.create_subprocess_exec(
        "open",
        str(target_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    if proc.returncode != 0:
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        log.warning("Failed to open session dir %s (rc=%s): %s", target_dir, proc.returncode, err)
        raise HTTPException(status_code=500, detail="无法在访达中打开录像文件夹")
    return OkResponse(ok=True)


@router.post("/sessions/{session_id}/purge-raw", response_model=PurgeRawResponse)
async def purge_session_raw(session_id: str, request: Request) -> PurgeRawResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.purge_session_raw(session_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/export-master", response_model=SessionSummaryModel)
async def export_session_master(session_id: str, request: Request) -> SessionSummaryModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.export_session_master(session_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/master/media")
async def get_session_master_media(session_id: str, request: Request) -> FileResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        session, mp4_path = await rt.resolve_session_master_file(session_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    return FileResponse(
        path=mp4_path,
        media_type="video/mp4",
        filename=str(session.get("master_mp4_name") or mp4_path.name),
    )


@router.post("/sessions/{session_id}/master/reveal", response_model=OkResponse)
async def reveal_session_master(session_id: str, request: Request) -> OkResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        _, mp4_path = await rt.resolve_session_master_file(session_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    if platform.system() != "Darwin":
        raise HTTPException(status_code=501, detail="当前系统不支持 Finder 定位文件")

    proc = await asyncio.create_subprocess_exec(
        "open",
        "-R",
        str(mp4_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    if proc.returncode != 0:
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        log.warning("Failed to reveal master file %s (rc=%s): %s", mp4_path, proc.returncode, err)
        raise HTTPException(status_code=500, detail="无法在访达中定位整场录像文件")
    return OkResponse(ok=True)


@router.post("/sessions/{session_id}/subtitles", response_model=SessionSummaryModel)
async def transcribe_session_subtitles(session_id: str, request: Request) -> SessionSummaryModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.transcribe_session_master(session_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/subtitles", response_model=SubtitleDetailModel)
async def get_session_subtitles(session_id: str, request: Request) -> SubtitleDetailModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.get_session_subtitles(session_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/subtitles/download")
async def download_session_subtitles(
    session_id: str,
    request: Request,
    fmt: SubtitleFormat = Query(default="srt", alias="format"),
) -> FileResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        filename, target_path, media_type = await rt.resolve_subtitle_download(
            "session", session_id, fmt
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    return FileResponse(
        path=target_path,
        media_type=media_type,
        filename=filename,
    )


@router.delete("/sessions/{session_id}", response_model=OkResponse)
async def delete_session(session_id: str, request: Request) -> OkResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        await rt.delete_session(session_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return OkResponse(ok=True)
