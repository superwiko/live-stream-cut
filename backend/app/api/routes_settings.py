"""Settings & host environment self-check endpoints (SPEC 5.1)."""

from __future__ import annotations

import asyncio
import contextlib
import platform
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from app.config import AppConfig, detect_proxy_env_vars
from app.core.paths import (
    detect_chrome,
    detect_ffprobe,
    disk_free_gb,
)
from app.core.paths import recordings_dir as default_recordings_dir
from app.repositories import params_repo
from app.schemas.models import (
    OkResponse,
    PickDirectoryResponse,
    SelfCheckResponse,
    SettingsModel,
    SettingsUpdateRequest,
    ToolCheckModel,
)
from app.services.media.probe import check_ffmpeg_version
from app.services.recorder.runtime import RecordRuntime

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _to_settings_model(params: dict[str, object], cfg: AppConfig) -> SettingsModel:
    payload = dict(params)
    payload["default_recordings_dir"] = str(default_recordings_dir(cfg.data_root))
    return SettingsModel.model_validate(payload)


def _escape_applescript_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


@router.get("", response_model=SettingsModel)
async def get_settings(request: Request) -> SettingsModel:
    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
    return _to_settings_model(params, cfg)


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
    return _to_settings_model(updated, cfg)


@router.post("/pick-directory", response_model=PickDirectoryResponse)
async def pick_directory(request: Request) -> PickDirectoryResponse:
    if platform.system() != "Darwin":
        raise HTTPException(status_code=501, detail="当前系统不支持 macOS 原生目录选择对话框")

    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
    current_dir = params_repo.resolve_recordings_dir(params, data_root=cfg.data_root)

    if current_dir.is_dir():
        escaped = _escape_applescript_str(str(current_dir))
        script = (
            'POSIX path of (choose folder with prompt "选择录像保存根目录" '
            f'default location POSIX file "{escaped}")'
        )
    else:
        script = 'POSIX path of (choose folder with prompt "选择录像保存根目录")'

    proc = await asyncio.create_subprocess_exec(
        "osascript",
        "-e",
        script,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=120.0)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        return PickDirectoryResponse(path=None, cancelled=True)

    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        lower_err = stderr_text.lower()
        if proc.returncode == 1 and ("-128" in stderr_text or "user canceled" in lower_err):
            return PickDirectoryResponse(path=None, cancelled=True)
        raise HTTPException(
            status_code=500,
            detail=f"打开目录选择器失败：{stderr_text or proc.returncode}",
        )

    picked = stdout_bytes.decode("utf-8", errors="replace").strip()
    if not picked:
        return PickDirectoryResponse(path=None, cancelled=True)
    resolved = str(Path(picked).expanduser().resolve())
    return PickDirectoryResponse(path=resolved, cancelled=False)


@router.post("/open-recordings-dir", response_model=OkResponse)
async def open_recordings_dir(request: Request) -> OkResponse:
    if platform.system() != "Darwin":
        raise HTTPException(status_code=501, detail="当前系统不支持 Finder 打开目录")

    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
    rec_dir = params_repo.resolve_recordings_dir(params, data_root=cfg.data_root)
    try:
        rec_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"无法创建录像根目录：{exc}") from exc

    proc = await asyncio.create_subprocess_exec(
        "open",
        str(rec_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    if proc.returncode != 0:
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise HTTPException(status_code=500, detail=f"打开目录失败：{err or proc.returncode}")
    return OkResponse(ok=True)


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
