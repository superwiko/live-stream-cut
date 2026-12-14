"""FastAPI application entrypoint and lifecycle management (SPEC 2.1 & 5)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes_clips import router as clips_router
from app.api.routes_rooms import router as rooms_router
from app.api.routes_session import router as session_router
from app.api.routes_settings import router as settings_router
from app.api.routes_sim import router as sim_router
from app.api.ws_console import router as ws_console_router
from app.api.ws_stream import router as ws_stream_router
from app.config import AppConfig, load_config
from app.core.clock import Clock, get_clock
from app.core.events import EventBus
from app.core.logging_setup import setup_file_logging
from app.db.database import DatabaseManager
from app.repositories import params_repo, sessions_repo
from app.services.adapters.douyin_selectors import ensure_selectors_file
from app.services.media.model_downloader import AsrModelDownloader
from app.services.media.subtitle_asr import ProbFn, TranscribeFn
from app.services.recorder.runtime import AdapterFactory, PipeFactory, RecordRuntime

log = logging.getLogger("main")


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
) -> FastAPI:
    """Create and configure the live-stream-cut FastAPI application."""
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
        )
        await runtime.refresh_settings_cache()
        purged = await runtime.purge_expired_raw_sessions()
        if purged:
            log.info(
                "Startup auto-purged raw FLV for %d expired session(s): %s",
                len(purged),
                purged,
            )

        app.state.config = cfg
        app.state.clock = clk
        app.state.db = db
        app.state.events = events
        app.state.runtime = runtime
        app.state.model_downloader = runtime.model_downloader

        try:
            yield
        finally:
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

    @app.get("/api/health", tags=["health"])
    async def health() -> dict[str, str]:
        return {"status": "ok", "mode": cfg.mode, "version": cfg.app_version}

    app.include_router(rooms_router)
    app.include_router(session_router)
    app.include_router(clips_router)
    app.include_router(settings_router)
    app.include_router(ws_console_router)
    app.include_router(ws_stream_router)
    if cfg.is_sim:
        app.include_router(sim_router)

    return app


app = create_app()
