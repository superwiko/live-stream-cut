"""FastAPI application entrypoint and lifecycle management (SPEC 2.1 & 5)."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes_clips import router as clips_router
from app.api.routes_rooms import router as rooms_router
from app.api.routes_session import router as session_router
from app.api.routes_settings import router as settings_router
from app.api.routes_setup import router as setup_router
from app.api.routes_sim import router as sim_router
from app.api.ws_console import router as ws_console_router
from app.api.ws_stream import router as ws_stream_router
from app.config import AppConfig, load_config
from app.core.clock import Clock, get_clock
from app.core.events import EventBus
from app.core.logging_setup import setup_file_logging
from app.core.paths import bundled_frontend_dist_dir
from app.core.security import LocalRequestSecurityMiddleware
from app.db.database import DatabaseManager
from app.repositories import params_repo, sessions_repo
from app.services.adapters.douyin_selectors import ensure_selectors_file
from app.services.media.browser_installer import BrowserInstaller
from app.services.media.model_downloader import AsrModelDownloader
from app.services.media.subtitle_asr import ProbFn, TranscribeFn
from app.services.recorder.runtime import AdapterFactory, PipeFactory, RecordRuntime
from app.services.updater import (
    AppUpdater,
    check_github_release,
    prune_obsolete_update_packages,
)

log = logging.getLogger("main")

# Prevent huggingface_hub Xet storage protocol from bypassing domestic mirrors (hf-mirror.com).
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")


def create_app(
    *,
    config: AppConfig | None = None,
    clock: Clock | None = None,
    adapter_factory: AdapterFactory | None = None,
    pipe_factory: PipeFactory | None = None,
    subtitle_transcribe_fn: TranscribeFn | None = None,
    subtitle_vad_prob_fn: ProbFn | None = None,
    subtitle_unload_idle_sec: float = 15.0,
    model_downloader: AsrModelDownloader | None = None,
    browser_installer: BrowserInstaller | None = None,
    app_updater: AppUpdater | None = None,
) -> FastAPI:
    """Create and configure the live-stream-cut FastAPI application."""
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    cfg = config or load_config()
    clk = clock or get_clock()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        setup_file_logging(cfg.data_root)
        ensure_selectors_file(cfg.data_root)

        db = DatabaseManager(data_root=cfg.data_root, clock=clk)
        conn = await db.connect()
        await db.migrate()

        params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
        rec_root = params_repo.resolve_recordings_dir(params, data_root=cfg.data_root)
        rec_root.mkdir(parents=True, exist_ok=True)

        recovered = await sessions_repo.recover_crashed_sessions(
            conn, recordings_root=rec_root, clock=clk
        )
        if recovered:
            log.warning("Recovered %d crashed recording session(s): %s", len(recovered), recovered)

        events = EventBus(clock=clk)
        runtime = RecordRuntime(
            conn,
            events,
            clk,
            config=cfg,
            adapter_factory=adapter_factory,
            pipe_factory=pipe_factory,
            subtitle_transcribe_fn=subtitle_transcribe_fn,
            subtitle_vad_prob_fn=subtitle_vad_prob_fn,
            subtitle_unload_idle_sec=subtitle_unload_idle_sec,
            model_downloader=model_downloader,
            browser_installer=browser_installer,
        )
        await runtime.refresh_settings_cache()
        purged = await runtime.purge_expired_raw_sessions()
        if purged:
            log.info(
                "Startup auto-purged raw FLV for %d expired session(s): %s",
                len(purged),
                purged,
            )

        if app_updater is not None:
            app_updater.bind_events(events)
            updater = app_updater
        else:
            updater = AppUpdater(events=events)

        app.state.config = cfg
        app.state.clock = clk
        app.state.db = db
        app.state.events = events
        app.state.runtime = runtime
        app.state.model_downloader = runtime.model_downloader
        app.state.browser_installer = runtime.browser_installer
        app.state.app_updater = updater

        async def _startup_update_check() -> None:
            try:
                await asyncio.sleep(3.0)
                current_params = await params_repo.get_all_params(conn, data_root=cfg.data_root)
                update_repo = str(current_params.get("update_repo") or "").strip()
                if not update_repo:
                    return
                check = await check_github_release(update_repo, cfg.app_version)
                if check.error:
                    return
                updater.set_latest_check(check)
                if not check.has_update:
                    await asyncio.to_thread(
                        prune_obsolete_update_packages, cfg.data_root / "updates"
                    )
                    return
                if not check.can_self_update:
                    return
                if not bool(current_params.get("auto_download_updates", True)):
                    return
                if str(getattr(runtime, "record_state", "stopped")) not in ("stopped", "idle"):
                    return
                if check.update_kind == "patch" and check.patch_url:
                    await updater.start_install(
                        cfg.data_root,
                        download_url=check.patch_url,
                        target_version=check.latest_version,
                        asset_name=check.patch_asset_name,
                        update_kind="patch",
                        expected_sha256=check.patch_sha256,
                    )
                elif check.download_url:
                    await updater.start_install(
                        cfg.data_root,
                        download_url=check.download_url,
                        target_version=check.latest_version,
                        asset_name=check.asset_name,
                        update_kind="dmg",
                        expected_sha256=check.dmg_sha256,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("Startup silent update check skipped: %s", exc)

        startup_update_task: asyncio.Task[None] | None = None
        if (
            cfg.mode != "sim"
            and os.environ.get("LIVE_CUT_DISABLE_STARTUP_UPDATE_CHECK", "").strip() != "1"
        ):
            startup_update_task = asyncio.create_task(
                _startup_update_check(),
                name="startup-update-check",
            )

        try:
            yield
        finally:
            if startup_update_task is not None and not startup_update_task.done():
                startup_update_task.cancel()
                with suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(startup_update_task, timeout=1.0)
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(updater.shutdown(), timeout=3.0)
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(runtime.shutdown(), timeout=12.0)
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(db.close(), timeout=2.0)

    app = FastAPI(
        title="live-stream-cut",
        version=cfg.app_version,
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:5175",
            "http://localhost:5175",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(LocalRequestSecurityMiddleware)

    @app.get("/api/health", tags=["health"])
    async def health() -> dict[str, str]:
        return {"status": "ok", "mode": cfg.mode, "version": cfg.app_version}

    app.include_router(rooms_router)
    app.include_router(session_router)
    app.include_router(clips_router)
    app.include_router(settings_router)
    app.include_router(setup_router)
    app.include_router(ws_console_router)
    app.include_router(ws_stream_router)
    if cfg.is_sim:
        app.include_router(sim_router)

    serve_frontend = os.environ.get("LIVE_CUT_SERVE_FRONTEND", "").strip() != "0"
    dist_dir = bundled_frontend_dist_dir() if serve_frontend else None
    if dist_dir is not None:
        _mount_frontend_spa(app, dist_dir)

    return app


def _mount_frontend_spa(app: FastAPI, dist_dir: Path) -> None:
    """Mount built frontend static assets and SPA catch-all after all /api and /ws routes."""
    resolved_dist = dist_dir.resolve()
    index_html = resolved_dist / "index.html"
    assets_dir = resolved_dist / "assets"
    if assets_dir.is_dir():
        app.mount(
            "/assets",
            StaticFiles(directory=str(assets_dir)),
            name="frontend-assets",
        )

    no_cache_headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    }

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str) -> FileResponse:
        cleaned = full_path.lstrip("/")
        if (
            cleaned == "api"
            or cleaned.startswith("api/")
            or cleaned == "ws"
            or cleaned.startswith("ws/")
        ):
            raise HTTPException(status_code=404, detail="Not Found")

        if cleaned:
            candidate = (resolved_dist / cleaned).resolve()
            if candidate.is_relative_to(resolved_dist) and candidate.is_file():
                if candidate == index_html:
                    return FileResponse(candidate, headers=no_cache_headers)
                return FileResponse(candidate)

        return FileResponse(index_html, headers=no_cache_headers)


app = create_app()
