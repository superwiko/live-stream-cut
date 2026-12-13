"""Settings & host environment self-check endpoints (SPEC 5.1)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.config import AppConfig, detect_proxy_env_vars
from app.core.paths import detect_chrome, detect_ffprobe, disk_free_gb
from app.repositories import params_repo
from app.schemas.models import (
    SelfCheckResponse,
    SettingsModel,
    SettingsUpdateRequest,
    ToolCheckModel,
)
from app.services.media.probe import check_ffmpeg_version
from app.services.recorder.runtime import RecordRuntime

router = APIRouter(prefix="/api/settings", tags=["settings"])


@router.get("", response_model=SettingsModel)
async def get_settings(request: Request) -> SettingsModel:
    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
    return SettingsModel.model_validate(params)


@router.put("", response_model=SettingsModel)
async def update_settings(body: SettingsUpdateRequest, request: Request) -> SettingsModel:
    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    clock = request.app.state.clock
    updates = body.model_dump(exclude_none=True)
    try:
        updated = await params_repo.set_params(
            conn, updates, data_root=cfg.data_root, clock=clock
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    rt: RecordRuntime = request.app.state.runtime
    await rt.refresh_settings_cache()
    return SettingsModel.model_validate(updated)


@router.get("/self-check", response_model=SelfCheckResponse)
async def self_check(request: Request) -> SelfCheckResponse:
    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
    rec_dir = params_repo.resolve_recordings_dir(params, data_root=cfg.data_root)
    warn_gb = float(params.get("disk_warn_gb", 5.0))
    free_gb = disk_free_gb(rec_dir)
    disk_ok = free_gb >= warn_gb

    chrome_path = detect_chrome()
    chrome_check = ToolCheckModel(
        ok=chrome_path is not None,
        path=str(chrome_path) if chrome_path is not None else None,
        meets_minimum=chrome_path is not None,
        message="Google Chrome 就绪" if chrome_path is not None else "未检测到正版 Google Chrome",
    )

    ffmpeg_info = await check_ffmpeg_version()
    ffmpeg_check = ToolCheckModel(
        ok=ffmpeg_info.ok,
        path=str(ffmpeg_info.path) if ffmpeg_info.path is not None else None,
        version=ffmpeg_info.version_raw,
        meets_minimum=ffmpeg_info.meets_minimum,
        message=ffmpeg_info.message,
    )

    ffprobe_path = detect_ffprobe()
    ffprobe_check = ToolCheckModel(
        ok=ffprobe_path is not None,
        path=str(ffprobe_path) if ffprobe_path is not None else None,
        meets_minimum=ffprobe_path is not None,
        message="ffprobe 就绪" if ffprobe_path is not None else "未检测到 ffprobe",
    )

    proxy_vars = sorted(detect_proxy_env_vars().keys())
    overall_ok = ffmpeg_check.ok and ffprobe_check.ok and disk_ok and (
        chrome_check.ok or cfg.is_sim
    )

    return SelfCheckResponse(
        ok=overall_ok,
        mode=cfg.mode,
        chrome=chrome_check,
        ffmpeg=ffmpeg_check,
        ffprobe=ffprobe_check,
        recordings_dir=str(rec_dir),
        disk_free_gb=free_gb,
        disk_warn_gb=warn_gb,
        disk_ok=disk_ok,
        proxy_env_detected=proxy_vars,
    )
