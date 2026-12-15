"""Clip metadata, retry, deletion, Finder reveal, Range video playback, and thumbnail routes."""

from __future__ import annotations

import asyncio
import logging
import platform

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from app.schemas.models import (
    ClipModel,
    ClipRecutRequest,
    ClipUpdateRequest,
    OkResponse,
    SubtitleDetailModel,
    SubtitleFormat,
)
from app.services.recorder.runtime import (
    ClipTooShortError,
    PathSecurityError,
    RecorderStateError,
    RecordRuntime,
    ResourceNotFoundError,
)

log = logging.getLogger("routes_clips")
router = APIRouter(prefix="/api/clips", tags=["clips"])


@router.patch("/{clip_id}", response_model=ClipModel)
async def update_clip(clip_id: str, body: ClipUpdateRequest, request: Request) -> ClipModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.update_clip_metadata(
            clip_id,
            title=body.title,
            rename_file=body.rename_file,
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/{clip_id}/retry", response_model=ClipModel)
async def retry_clip(clip_id: str, request: Request) -> ClipModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.retry_clip(clip_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/{clip_id}/recut", response_model=ClipModel)
async def recut_clip(clip_id: str, body: ClipRecutRequest, request: Request) -> ClipModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.recut_clip(
            clip_id,
            start_ms=body.start_ms,
            end_ms=body.end_ms,
            mode=body.mode,
            create_new=body.create_new,
        )
    except ClipTooShortError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.delete("/{clip_id}", response_model=OkResponse)
async def delete_clip(clip_id: str, request: Request) -> OkResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        await rt.delete_clip(clip_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return OkResponse(ok=True)


@router.post("/{clip_id}/reveal", response_model=OkResponse)
async def reveal_clip(clip_id: str, request: Request) -> OkResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        _, mp4_path = await rt.resolve_clip_file(clip_id, kind="media")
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
        log.warning("Failed to reveal clip %s (rc=%s): %s", mp4_path, proc.returncode, err)
        raise HTTPException(status_code=500, detail="无法在访达中定位切片文件")
    return OkResponse(ok=True)


@router.get("/{clip_id}/media")
async def get_clip_media(clip_id: str, request: Request) -> FileResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        clip, mp4_path = await rt.resolve_clip_file(clip_id, kind="media")
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    return FileResponse(
        path=mp4_path,
        media_type="video/mp4",
        filename=str(clip["file_name"]),
    )


@router.get("/{clip_id}/thumb")
async def get_clip_thumb(clip_id: str, request: Request) -> FileResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        clip, thumb_path = await rt.resolve_clip_file(clip_id, kind="thumb")
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    return FileResponse(
        path=thumb_path,
        media_type="image/jpeg",
        filename=str(clip["thumb_name"] or thumb_path.name),
    )


@router.post("/{clip_id}/subtitles", response_model=ClipModel)
async def transcribe_clip_subtitles(clip_id: str, request: Request) -> ClipModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.transcribe_clip(clip_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecorderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/{clip_id}/subtitles", response_model=SubtitleDetailModel)
async def get_clip_subtitles(clip_id: str, request: Request) -> SubtitleDetailModel:
    rt: RecordRuntime = request.app.state.runtime
    try:
        return await rt.get_clip_subtitles(clip_id)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/{clip_id}/subtitles/download")
async def download_clip_subtitles(
    clip_id: str,
    request: Request,
    fmt: SubtitleFormat = Query(default="srt", alias="format"),
) -> FileResponse:
    rt: RecordRuntime = request.app.state.runtime
    try:
        filename, target_path, media_type = await rt.resolve_subtitle_download("clip", clip_id, fmt)
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    return FileResponse(
        path=target_path,
        media_type=media_type,
        filename=filename,
    )
