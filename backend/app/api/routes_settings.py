"""Settings & host environment self-check endpoints (SPEC 5.1)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import platform
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException, Request

from app.config import AppConfig, detect_proxy_env_vars
from app.core.paths import (
    detect_browser,
    detect_ffprobe,
    disk_free_gb,
)
from app.core.paths import recordings_dir as default_recordings_dir
from app.repositories import params_repo
from app.schemas.models import (
    AsrModelDownloadRequest,
    AsrModelStatusModel,
    OkResponse,
    PickDirectoryRequest,
    PickDirectoryResponse,
    SelfCheckResponse,
    SettingsModel,
    SettingsUpdateRequest,
    ToolCheckModel,
)
from app.services.media.model_downloader import AsrModelDownloader
from app.services.media.probe import check_ffmpeg_version
from app.services.media.subtitle_asr import check_asr_environment
from app.services.recorder.runtime import RecordRuntime

log = logging.getLogger("routes_settings")
router = APIRouter(prefix="/api/settings", tags=["settings"])


def _to_settings_model(params: dict[str, object], cfg: AppConfig) -> SettingsModel:
    payload = dict(params)
    payload["default_recordings_dir"] = str(default_recordings_dir(cfg.data_root))
    payload["default_asr_models_dir"] = str(params_repo.default_asr_models_dir(cfg.data_root))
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
async def pick_directory(
    request: Request,
    body: PickDirectoryRequest | None = Body(default=None),
) -> PickDirectoryResponse:
    if platform.system() != "Darwin":
        raise HTTPException(status_code=501, detail="当前系统不支持 macOS 原生目录选择对话框")

    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    params = await params_repo.get_all_params(conn, data_root=cfg.data_root)

    prompt_text = (
        body.prompt.strip()
        if body is not None and body.prompt and body.prompt.strip()
        else "选择录像保存根目录"
    )
    if body is not None and body.default_path and body.default_path.strip():
        try:
            current_dir = Path(body.default_path.strip()).expanduser().resolve()
        except (OSError, RuntimeError):
            current_dir = params_repo.resolve_recordings_dir(params, data_root=cfg.data_root)
    else:
        current_dir = params_repo.resolve_recordings_dir(params, data_root=cfg.data_root)

    escaped_prompt = _escape_applescript_str(prompt_text)
    if current_dir.is_dir():
        escaped_path = _escape_applescript_str(str(current_dir))
        script = (
            f'POSIX path of (choose folder with prompt "{escaped_prompt}" '
            f'default location POSIX file "{escaped_path}")'
        )
    else:
        script = f'POSIX path of (choose folder with prompt "{escaped_prompt}")'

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
        log.warning("macOS folder picker failed (rc=%s): %s", proc.returncode, stderr_text)
        raise HTTPException(
            status_code=500,
            detail="无法打开文件夹选择器，请稍后重试",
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
        log.warning("Failed to create recordings dir %s: %s", rec_dir, exc)
        raise HTTPException(
            status_code=500, detail="无法创建录像文件夹，请检查保存路径权限"
        ) from exc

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
        log.warning("Failed to open recordings dir %s (rc=%s): %s", rec_dir, proc.returncode, err)
        raise HTTPException(status_code=500, detail="无法在访达中打开录像文件夹")
    return OkResponse(ok=True)


@router.post("/open-storage-settings", response_model=OkResponse)
async def open_storage_settings() -> OkResponse:
    """Open macOS System Settings -> General -> Storage pane."""
    if platform.system() != "Darwin":
        raise HTTPException(status_code=501, detail="当前系统不支持打开 macOS 储存空间设置")

    proc = await asyncio.create_subprocess_exec(
        "open",
        "x-apple.systempreferences:com.apple.settings.Storage",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    if proc.returncode != 0:
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        log.warning("Failed to open macOS Storage settings (rc=%s): %s", proc.returncode, err)
        raise HTTPException(status_code=500, detail="无法打开系统储存空间设置")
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

    detected_browser = detect_browser(cfg.data_root)
    chrome_check = ToolCheckModel(
        ok=detected_browser is not None,
        path=str(detected_browser.path) if detected_browser is not None else None,
        meets_minimum=detected_browser is not None,
        message=(
            f"{detected_browser.display_name} 已就绪"
            if detected_browser is not None
            else "尚未检测到直播间读取组件"
        ),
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
        message=(
            "视频分析组件已就绪"
            if ffprobe_path is not None
            else "视频处理组件缺失或版本过低，请重新安装 LiveCut"
        ),
    )

    asr_models_dir = params_repo.resolve_asr_models_dir(params, data_root=cfg.data_root)
    asr_model_name = str(params.get("asr_model_name") or params_repo.DEFAULT_ASR_MODEL_NAME)
    asr_check = check_asr_environment(asr_models_dir, asr_model_name)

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
        asr=asr_check,
        recordings_dir=str(rec_dir),
        disk_free_gb=free_gb,
        disk_warn_gb=warn_gb,
        disk_ok=disk_ok,
        proxy_env_detected=proxy_vars,
    )


async def _resolve_current_models_dir(request: Request) -> Path:
    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
    return params_repo.resolve_asr_models_dir(params, data_root=cfg.data_root)


@router.get("/asr-models/status", response_model=AsrModelStatusModel)
async def get_asr_models_status(request: Request) -> AsrModelStatusModel:
    models_dir = await _resolve_current_models_dir(request)
    downloader: AsrModelDownloader = request.app.state.model_downloader
    return downloader.get_status(models_dir)


@router.post("/asr-models/download", response_model=AsrModelStatusModel)
async def start_asr_models_download(
    request: Request,
    body: AsrModelDownloadRequest | None = Body(default=None),
) -> AsrModelStatusModel:
    models_dir = await _resolve_current_models_dir(request)
    downloader: AsrModelDownloader = request.app.state.model_downloader
    use_mirror = body.use_mirror if body is not None else True
    try:
        return await downloader.start_download(models_dir, use_mirror=use_mirror)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/asr-models/cancel", response_model=AsrModelStatusModel)
async def cancel_asr_models_download(request: Request) -> AsrModelStatusModel:
    models_dir = await _resolve_current_models_dir(request)
    downloader: AsrModelDownloader = request.app.state.model_downloader
    return await downloader.cancel_download(models_dir)


@router.post("/asr-models/uninstall", response_model=AsrModelStatusModel)
async def uninstall_asr_models(request: Request) -> AsrModelStatusModel:
    """Safely uninstall only LiveCut's known local ASR model artifacts."""
    models_dir = await _resolve_current_models_dir(request)
    downloader: AsrModelDownloader = request.app.state.model_downloader
    runtime: RecordRuntime = request.app.state.runtime
    if runtime.subtitle_worker.has_active_jobs:
        raise HTTPException(status_code=409, detail="正在生成字幕，请完成后再卸载")

    unloaded = await runtime.subtitle_worker.unload_if_idle()
    if not unloaded:
        raise HTTPException(status_code=409, detail="正在生成字幕，请完成后再卸载")

    try:
        status = await downloader.uninstall(models_dir)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        log.warning("Failed to uninstall ASR models under %s: %s", models_dir, exc)
        raise HTTPException(status_code=500, detail="卸载字幕组件失败，请检查目录权限") from exc

    conn = request.app.state.db.conn
    await params_repo.set_params(conn, {"asr_auto_transcribe": False})
    await runtime.refresh_settings_cache()
    return status


@router.post("/open-asr-models-dir", response_model=OkResponse)
async def open_asr_models_dir(request: Request) -> OkResponse:
    """Reveal the currently configured ASR models directory in macOS Finder."""
    if platform.system() != "Darwin":
        raise HTTPException(status_code=501, detail="当前系统不支持 Finder 打开目录")

    models_dir = await _resolve_current_models_dir(request)
    try:
        models_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("Failed to create ASR models dir %s: %s", models_dir, exc)
        raise HTTPException(
            status_code=500, detail="无法创建字幕组件目录，请检查保存路径权限"
        ) from exc

    proc = await asyncio.create_subprocess_exec(
        "open",
        str(models_dir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    if proc.returncode != 0:
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        log.warning(
            "Failed to open ASR models dir %s (rc=%s): %s", models_dir, proc.returncode, err
        )
        raise HTTPException(status_code=500, detail="无法在访达中打开字幕组件目录")
    return OkResponse(ok=True)
