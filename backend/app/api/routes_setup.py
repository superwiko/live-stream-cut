"""First-run setup wizard gate, bundled Chromium installer, update checker, and external opener."""

from __future__ import annotations

import asyncio
import logging
import platform
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, Request

from app.config import AppConfig
from app.core.paths import detect_ffprobe, disk_free_gb
from app.repositories import params_repo
from app.schemas.models import (
    BrowserInstallStatusModel,
    OkResponse,
    OpenExternalRequest,
    SetupStatusResponse,
    ToolCheckModel,
    UpdateCheckResponse,
    UpdateInstallRequest,
    UpdateInstallStatusModel,
)
from app.services.media.browser_installer import BrowserInstaller
from app.services.media.model_downloader import AsrModelDownloader
from app.services.media.probe import check_ffmpeg_version
from app.services.updater import AppUpdater, check_github_release

log = logging.getLogger("routes_setup")
router = APIRouter(tags=["setup"])


def validate_external_https_url(raw_url: str) -> str:
    """Strictly validate an external URL to allow only well-formed ``https://`` URLs."""
    url = raw_url.strip()
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("仅允许合法的 https:// 外部链接（不允许空白或控制字符）")
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise ValueError("仅允许打开以 https:// 开头的外部链接")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("外部链接不允许包含凭据信息")
    return url


async def _collect_setup_status(request: Request) -> SetupStatusResponse:
    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    params = await params_repo.get_all_params(conn, data_root=cfg.data_root)

    setup_completed = bool(params.get("setup_completed", False))
    rec_dir = params_repo.resolve_recordings_dir(params, data_root=cfg.data_root)
    free_gb = disk_free_gb(rec_dir)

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

    browser_installer: BrowserInstaller = request.app.state.browser_installer
    browser_status = browser_installer.get_status(cfg.data_root)

    asr_models_dir = params_repo.resolve_asr_models_dir(params, data_root=cfg.data_root)
    model_downloader: AsrModelDownloader = request.app.state.model_downloader
    asr_models = model_downloader.get_status(asr_models_dir)

    # Note: ASR models are strictly optional and MUST NEVER block required_ready.
    required_ready = (
        ffmpeg_check.ok and ffprobe_check.ok and (browser_status.ready or cfg.mode == "sim")
    )
    needs_setup = (not setup_completed) or (not required_ready)

    return SetupStatusResponse(
        setup_completed=setup_completed,
        required_ready=required_ready,
        needs_setup=needs_setup,
        mode=cfg.mode,
        ffmpeg=ffmpeg_check,
        ffprobe=ffprobe_check,
        browser=browser_status,
        asr_models=asr_models,
        recordings_dir=str(rec_dir),
        disk_free_gb=free_gb,
    )


@router.get("/api/setup/status", response_model=SetupStatusResponse)
async def get_setup_status(request: Request) -> SetupStatusResponse:
    return await _collect_setup_status(request)


@router.post("/api/setup/complete", response_model=SetupStatusResponse)
async def complete_setup(request: Request) -> SetupStatusResponse:
    status = await _collect_setup_status(request)
    if not status.required_ready:
        missing: list[str] = []
        if not status.ffmpeg.ok:
            missing.append("视频处理组件（FFmpeg）")
        if not status.ffprobe.ok:
            missing.append("视频分析组件")
        if not status.browser.ready and status.mode != "sim":
            missing.append("直播间读取浏览器")
        detail = f"运行环境尚未就绪，缺少：{'、'.join(missing) or '必要组件'}"
        raise HTTPException(status_code=409, detail=detail)

    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    clock = request.app.state.clock
    await params_repo.set_params(
        conn,
        {"setup_completed": True},
        data_root=cfg.data_root,
        clock=clock,
    )
    return status.model_copy(update={"setup_completed": True, "needs_setup": False})


@router.post("/api/setup/install-browser", response_model=BrowserInstallStatusModel)
async def install_browser(request: Request) -> BrowserInstallStatusModel:
    cfg: AppConfig = request.app.state.config
    browser_installer: BrowserInstaller = request.app.state.browser_installer
    return await browser_installer.start_install(cfg.data_root)


@router.post("/api/setup/cancel-browser-install", response_model=BrowserInstallStatusModel)
async def cancel_browser_install(request: Request) -> BrowserInstallStatusModel:
    cfg: AppConfig = request.app.state.config
    browser_installer: BrowserInstaller = request.app.state.browser_installer
    return await browser_installer.cancel_install(cfg.data_root)


@router.get("/api/app/check-update", response_model=UpdateCheckResponse)
async def check_update(
    request: Request,
    repo: str | None = Query(default=None, max_length=200),
) -> UpdateCheckResponse:
    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    updater: AppUpdater = request.app.state.app_updater
    if repo is not None and repo.strip():
        target_repo = repo.strip()
    else:
        params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
        target_repo = str(params.get("update_repo") or "").strip()
    result = await check_github_release(target_repo, cfg.app_version)
    updater.set_latest_check(result)
    return result


def _is_runtime_busy_for_restart(request: Request) -> bool:
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None:
        return False
    record_state = str(getattr(runtime, "record_state", "stopped"))
    if record_state not in ("stopped", "idle"):
        return True
    slicer = getattr(runtime, "slicer", None)
    if slicer is not None and int(getattr(slicer, "active_count", 0)) > 0:
        return True
    master_sessions = getattr(runtime, "_master_exporting_sessions", None)
    if master_sessions:
        return True
    master_tasks = getattr(runtime, "_master_export_tasks", None)
    return bool(master_tasks and any(not t.done() for t in master_tasks.values()))


@router.get("/api/app/update/status", response_model=UpdateInstallStatusModel)
async def get_app_update_status(request: Request) -> UpdateInstallStatusModel:
    updater: AppUpdater = request.app.state.app_updater
    return updater.get_status()


@router.post("/api/app/update/install", response_model=UpdateInstallStatusModel)
async def install_app_update(
    request: Request,
    body: UpdateInstallRequest | None = None,
) -> UpdateInstallStatusModel:
    cfg: AppConfig = request.app.state.config
    conn = request.app.state.db.conn
    updater: AppUpdater = request.app.state.app_updater

    req_body = body or UpdateInstallRequest()
    download_url = (req_body.download_url or "").strip()
    target_version = req_body.target_version
    asset_name = req_body.asset_name
    update_kind = req_body.update_kind
    expected_sha256 = req_body.expected_sha256

    if not download_url:
        params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
        target_repo = str(params.get("update_repo") or "").strip()
        check = await check_github_release(target_repo, cfg.app_version)
        updater.set_latest_check(check)
        if not check.has_update:
            raise HTTPException(
                status_code=409,
                detail=check.message or "当前没有可下载的新版本更新",
            )
        prefer_patch = update_kind == "patch" or (
            update_kind is None and check.update_kind == "patch"
        )
        if prefer_patch and check.patch_url:
            download_url = check.patch_url
            target_version = target_version or check.latest_version
            asset_name = asset_name or check.patch_asset_name
            update_kind = "patch"
            expected_sha256 = expected_sha256 or check.patch_sha256
        elif check.download_url:
            download_url = check.download_url
            target_version = target_version or check.latest_version
            asset_name = asset_name or check.asset_name
            update_kind = "dmg"
            expected_sha256 = expected_sha256 or check.dmg_sha256
        else:
            raise HTTPException(
                status_code=409,
                detail=check.message or "当前没有可下载的 macOS 安装包更新",
            )

    try:
        return await updater.start_install(
            cfg.data_root,
            download_url=download_url,
            target_version=target_version,
            asset_name=asset_name,
            update_kind=update_kind,
            expected_sha256=expected_sha256,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/app/update/apply", response_model=UpdateInstallStatusModel)
async def apply_app_update(request: Request) -> UpdateInstallStatusModel:
    if _is_runtime_busy_for_restart(request):
        raise HTTPException(status_code=409, detail="当前正在录制或导出中，请停止后再重启升级")

    cfg: AppConfig = request.app.state.config
    updater: AppUpdater = request.app.state.app_updater
    request_quit = getattr(request.app.state, "request_app_quit", None)
    try:
        return await updater.apply_update(cfg.data_root, request_quit=request_quit)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/app/update/cancel", response_model=UpdateInstallStatusModel)
async def cancel_app_update(request: Request) -> UpdateInstallStatusModel:
    updater: AppUpdater = request.app.state.app_updater
    return await updater.cancel_install()


@router.post("/api/app/window/close", response_model=OkResponse)
async def close_app_window(request: Request) -> OkResponse:
    """Close LiveCut's standalone desktop UI window without stopping the backend."""
    closer = getattr(request.app.state, "close_ui_window", None)
    if callable(closer):
        await asyncio.to_thread(closer)
    return OkResponse(ok=True)


@router.post("/api/app/open-external", response_model=OkResponse)
async def open_external(body: OpenExternalRequest) -> OkResponse:
    try:
        safe_url = validate_external_https_url(body.url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if platform.system() != "Darwin":
        raise HTTPException(status_code=501, detail="当前系统不支持 macOS 原生外部链接打开")

    proc = await asyncio.create_subprocess_exec(
        "open",
        safe_url,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    if proc.returncode != 0:
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        log.warning("Failed to open external URL %s (rc=%s): %s", safe_url, proc.returncode, err)
        raise HTTPException(status_code=500, detail="无法打开外部链接，请稍后重试")
    return OkResponse(ok=True)
