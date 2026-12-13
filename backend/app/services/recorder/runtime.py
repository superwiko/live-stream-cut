"""M1 RecordRuntime: stream discovery, single-process FLV relay, bitrate & state machine (SPEC 4.4).

Manages:
- Connection lifecycle: ``idle`` -> ``connecting`` -> ``previewing`` -> ``reconnecting``/``ended``
- Orthogonal record state (``stopped`` <-> ``recording``, wired with tag-sink hooks for M2)
- Single ``FlvParser`` decoding chunks from ``IngestPipe`` and fanning out to ``StreamHub``
  (plus any registered M2 master-writer sink) without double parsing
- Real-time rolling 2-second bitrate tracking & periodic disk-space checks
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

import aiosqlite

from app.config import AppConfig
from app.core.clock import Clock, get_clock
from app.core.events import EventBus
from app.core.paths import disk_free_gb
from app.repositories import params_repo, rooms_repo
from app.schemas import ws_console
from app.schemas.models import (
    ClipModel,
    ConnectionState,
    ConnectResponse,
    GapModel,
    MarkModel,
    RecordState,
    SessionSnapshotModel,
)
from app.services.adapters.base import (
    DiscoveredStream,
    IngestSource,
    LiveEndedError,
    PlatformAdapter,
    StreamDiscoveryError,
    StreamMeta,
)
from app.services.adapters.douyin import DouyinAdapter
from app.services.adapters.sim import SimAdapter
from app.services.media.flv import FlvParser, FlvTag, StreamHub
from app.services.media.ingest_pipe import IngestPipe

log = logging.getLogger("record_runtime")

AdapterFactory = Callable[[str], PlatformAdapter]
PipeFactory = Callable[[], IngestPipe]
TagSink = Callable[[bytes | None, Sequence[FlvTag]], None]


class RecordRuntime:
    """Single-room livestream preview & recording runtime coordinator."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        events: EventBus,
        clock: Clock | None = None,
        *,
        config: AppConfig,
        adapter_factory: AdapterFactory | None = None,
        pipe_factory: PipeFactory | None = None,
        first_data_timeout_sec: float = 8.0,
        tick_interval_sec: float = 0.5,
    ) -> None:
        self.conn = conn
        self.events = events
        self.clock: Clock = clock or get_clock()
        self.config = config
        self._adapter_factory = adapter_factory
        self._pipe_factory = pipe_factory or IngestPipe
        self._first_data_timeout_sec = max(1.0, first_data_timeout_sec)
        self._tick_interval_sec = max(0.1, tick_interval_sec)

        self.stream_hub = StreamHub(max_buffer_sec=2.0, now=self.clock.monotonic)
        self._op_lock = asyncio.Lock()
        self._tag_sinks: list[TagSink] = []

        self._connection_state: ConnectionState = "idle"
        self._record_state: RecordState = "stopped"
        self._platform: str = "sim" if config.is_sim else "douyin"
        self._room_id: str | None = None
        self._room_ref: str | None = None
        self._room_title: str = ""
        self._stream_meta: StreamMeta | None = None
        self._source: IngestSource | None = None
        self._session_id: str | None = None
        self._last_error: str | None = None

        self._elapsed_ms: int = 0
        self._cursor_ms: int = 0
        self._marks: list[MarkModel] = []
        self._gaps: list[GapModel] = []
        self._clips: list[ClipModel] = []

        self._adapter: PlatformAdapter | None = None
        self._pipe: IngestPipe | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._tick_task: asyncio.Task[None] | None = None
        self._drop_task: asyncio.Task[None] | None = None

        self._bitrate_samples: deque[tuple[float, int]] = deque()
        self._recordings_root: Path = config.data_root / "recordings"
        self._disk_warn_gb: float = 5.0
        self._disk_stop_gb: float = 1.0

    def add_tag_sink(self, sink: TagSink) -> None:
        """Register an additional consumer of parsed FLV tags (used by M2 master writer)."""
        if sink not in self._tag_sinks:
            self._tag_sinks.append(sink)

    def remove_tag_sink(self, sink: TagSink) -> None:
        if sink in self._tag_sinks:
            self._tag_sinks.remove(sink)

    @property
    def connection_state(self) -> ConnectionState:
        return self._connection_state

    @property
    def record_state(self) -> RecordState:
        return self._record_state

    @property
    def stream_meta(self) -> StreamMeta | None:
        return self._stream_meta

    async def refresh_settings_cache(self) -> None:
        params = await params_repo.get_all_params(self.conn, data_root=self.config.data_root)
        self._recordings_root = params_repo.resolve_recordings_dir(
            params, data_root=self.config.data_root
        )
        self._disk_warn_gb = float(params.get("disk_warn_gb", 5.0))
        self._disk_stop_gb = float(params.get("disk_stop_gb", 1.0))

    def _create_adapter(self, room_ref: str) -> PlatformAdapter:
        if self._adapter_factory is not None:
            return self._adapter_factory(room_ref)
        if self.config.is_sim or room_ref.strip().lower().startswith("sim:"):
            return SimAdapter()
        return DouyinAdapter(data_root=self.config.data_root)

    def _compute_bitrate_bps(self) -> int:
        now = self.clock.monotonic()
        cutoff = now - 2.0
        while self._bitrate_samples and self._bitrate_samples[0][0] < cutoff:
            self._bitrate_samples.popleft()
        if not self._bitrate_samples:
            return 0
        total_bytes = sum(sz for _, sz in self._bitrate_samples)
        span = max(0.25, now - self._bitrate_samples[0][0])
        return int(round((total_bytes * 8.0) / span))

    def _publish_session_state(self) -> None:
        ev = ws_console.SessionStateEvent(
            connection_state=self._connection_state,
            record_state=self._record_state,
            platform=self._platform,
            room_id=self._room_id,
            room_ref=self._room_ref,
            room_title=self._room_title,
            session_id=self._session_id,
            stream=self._stream_meta.to_model() if self._stream_meta is not None else None,
            last_error=self._last_error,
        )
        self.events.publish("session_state", ws_console.frame_data(ev))

    def _publish_alert(
        self,
        *,
        alert_id: str,
        kind: str,
        message: str,
        level: Literal["info", "warning", "error"] = "info",
        active: bool = True,
    ) -> None:
        ev = ws_console.AlertEvent(
            id=alert_id,
            level=level,
            kind=kind,
            message=message,
            active=active,
        )
        self.events.publish("alert", ws_console.frame_data(ev))

    def snapshot(self) -> SessionSnapshotModel:
        free_gb = disk_free_gb(self._recordings_root)
        return SessionSnapshotModel(
            mode=self.config.mode,
            connection_state=self._connection_state,
            record_state=self._record_state,
            platform=self._platform,
            room_id=self._room_id,
            room_ref=self._room_ref,
            room_title=self._room_title,
            stream=self._stream_meta.to_model() if self._stream_meta is not None else None,
            session_id=self._session_id,
            elapsed_ms=self._elapsed_ms,
            cursor_ms=self._cursor_ms,
            current_segment_ms=max(0, self._elapsed_ms - self._cursor_ms),
            bitrate_bps=self._compute_bitrate_bps(),
            disk_free_gb=free_gb,
            disk_warning=free_gb < self._disk_warn_gb,
            marks=list(self._marks),
            gaps=list(self._gaps),
            clips=list(self._clips),
            last_error=self._last_error,
        )

    async def _start_pipe_for_source(self, source: IngestSource) -> IngestPipe:
        pipe = self._pipe_factory()
        try:
            if source.kind == "sim":
                if source.sim_spec is None:
                    raise StreamDiscoveryError("Sim ingest source missing SimStreamSpec")
                await pipe.start_sim(source.sim_spec)
            else:
                if not source.url:
                    raise StreamDiscoveryError("URL ingest source missing url")
                await pipe.start_url(source.url, headers=source.headers)
        except Exception:
            await pipe.stop()
            raise

        first_t = asyncio.create_task(pipe.first_data_event.wait())
        exit_t = asyncio.create_task(pipe.exited.wait())
        try:
            _, pending = await asyncio.wait(
                {first_t, exit_t},
                timeout=self._first_data_timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            for p in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await p
        except BaseException:
            first_t.cancel()
            exit_t.cancel()
            await pipe.stop()
            raise

        if not pipe.first_data_event.is_set():
            stderr = pipe.last_stderr
            rc = pipe.returncode
            await pipe.stop()
            raise StreamDiscoveryError(
                f"拉流启动超时或立即退出 (rc={rc})" + (f": {stderr}" if stderr else "")
            )
        return pipe

    async def _pump_flv(self, pipe: IngestPipe) -> None:
        parser = FlvParser()
        try:
            async for chunk in pipe.flv_stream():
                now = self.clock.monotonic()
                self._bitrate_samples.append((now, len(chunk)))
                try:
                    tags = parser.feed(chunk)
                except ValueError as exc:
                    log.warning("Malformed FLV bytes from ingest pipe: %s", exc)
                    continue
                self.stream_hub.feed_parsed(parser.header, tags, raw_byte_count=len(chunk))
                for sink in tuple(self._tag_sinks):
                    try:
                        sink(parser.header, tags)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("FLV tag sink error: %s", exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("FLV relay pump stopped with error: %s", exc)

    async def _tick_loop(self) -> None:
        try:
            while self._connection_state in ("previewing", "reconnecting"):
                await asyncio.sleep(self._tick_interval_sec)
                if self._connection_state not in ("previewing", "reconnecting"):
                    break
                tick = ws_console.RecordTickEvent(
                    elapsed_ms=self._elapsed_ms,
                    cursor_ms=self._cursor_ms,
                    current_segment_ms=max(0, self._elapsed_ms - self._cursor_ms),
                    bitrate_bps=self._compute_bitrate_bps(),
                    disk_free_gb=disk_free_gb(self._recordings_root),
                )
                self.events.publish("record_tick", ws_console.frame_data(tick))
        except asyncio.CancelledError:
            raise

    async def _stop_pipe_and_pump(self) -> None:
        pump = self._pump_task
        self._pump_task = None
        if pump is not None and not pump.done():
            pump.cancel()
        pipe = self._pipe
        self._pipe = None
        if pipe is not None:
            await pipe.stop()
        if pump is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pump
        self._bitrate_samples.clear()

    async def _disconnect_unlocked(self, *, reset_error: bool = True) -> None:
        drop_task = self._drop_task
        self._drop_task = None
        if drop_task is not None and not drop_task.done():
            drop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await drop_task

        tick_task = self._tick_task
        self._tick_task = None
        if tick_task is not None and not tick_task.done():
            tick_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await tick_task

        await self._stop_pipe_and_pump()
        self.stream_hub.reset()

        adapter = self._adapter
        self._adapter = None
        if adapter is not None:
            with contextlib.suppress(Exception):
                await adapter.close()

        self._connection_state = "idle"
        self._record_state = "stopped"
        self._room_id = None
        self._room_ref = None
        self._room_title = ""
        self._stream_meta = None
        self._source = None
        self._session_id = None
        self._elapsed_ms = 0
        self._cursor_ms = 0
        self._marks.clear()
        self._gaps.clear()
        self._clips.clear()
        if reset_error:
            self._last_error = None

    async def connect(
        self,
        room_ref: str,
        *,
        room_name: str | None = None,
    ) -> ConnectResponse:
        """Discover highest-quality live stream, start single-process FLV relay, and save room."""
        cleaned_ref = room_ref.strip()
        if not cleaned_ref:
            raise StreamDiscoveryError("room_ref 不能为空")

        async with self._op_lock:
            await self.refresh_settings_cache()
            await self._disconnect_unlocked(reset_error=True)

            self._connection_state = "connecting"
            self._room_ref = cleaned_ref
            self._publish_session_state()

            adapter = self._create_adapter(cleaned_ref)
            self._adapter = adapter
            try:
                discovered: DiscoveredStream = await adapter.discover(cleaned_ref)
                pipe = await self._start_pipe_for_source(discovered.source)
            except LiveEndedError as exc:
                self._last_error = str(exc)
                await self._disconnect_unlocked(reset_error=False)
                self._connection_state = "ended"
                self._publish_session_state()
                raise
            except Exception as exc:
                self._last_error = str(exc)
                await self._disconnect_unlocked(reset_error=False)
                self._publish_session_state()
                raise

            display_name = (room_name or "").strip() or discovered.room_title
            saved = await rooms_repo.upsert_room(
                self.conn,
                room_id=discovered.room_id,
                room_ref=discovered.room_ref,
                name=display_name,
                platform=discovered.platform,
                overwrite_name=bool(room_name and room_name.strip()),
                clock=self.clock,
            )

            self._platform = discovered.platform
            self._room_id = discovered.room_id
            self._room_ref = discovered.room_ref
            self._room_title = str(saved["name"] or discovered.room_title)
            self._stream_meta = discovered.meta
            self._source = discovered.source
            self._pipe = pipe
            self._connection_state = "previewing"
            self._last_error = None

            loop = asyncio.get_running_loop()
            self._pump_task = loop.create_task(self._pump_flv(pipe))
            self._tick_task = loop.create_task(self._tick_loop())
            self._publish_session_state()

            return ConnectResponse(
                platform=self._platform,
                room_id=self._room_id,
                room_ref=self._room_ref,
                room_title=self._room_title,
                connection_state=self._connection_state,
                stream=discovered.meta.to_model(),
                candidates_count=discovered.candidates_count,
            )

    async def disconnect(self) -> SessionSnapshotModel:
        """Stop ingest pipe, close adapter, reset StreamHub, and return idle snapshot."""
        async with self._op_lock:
            await self._disconnect_unlocked(reset_error=True)
            self._publish_session_state()
            return self.snapshot()

    async def simulate_drop(self, duration_sec: float = 5.0) -> None:
        """Sim-mode helper: drop the active FLV pipe for ``duration_sec`` and reconnect."""
        if not self.config.is_sim:
            raise RuntimeError("simulate_drop is only supported in sim mode")
        async with self._op_lock:
            if self._connection_state != "previewing" or self._source is None:
                raise RuntimeError("当前未处于预览连接状态，无法模拟断流")
            source = self._source
            await self._stop_pipe_and_pump()
            self.stream_hub.reset()
            self._connection_state = "reconnecting"
            self._publish_session_state()
            self._publish_alert(
                alert_id="sim_drop",
                kind="stream_reconnecting",
                message=f"模拟断流 {duration_sec:.1f} 秒，正在重连…",
                level="warning",
                active=True,
            )

            async def _recover() -> None:
                try:
                    await asyncio.sleep(duration_sec)
                    async with self._op_lock:
                        if self._connection_state != "reconnecting" or self._source is not source:
                            return
                        pipe = await self._start_pipe_for_source(source)
                        self._pipe = pipe
                        self._connection_state = "previewing"
                        self._pump_task = asyncio.get_running_loop().create_task(
                            self._pump_flv(pipe)
                        )
                        self._publish_session_state()
                        self._publish_alert(
                            alert_id="sim_drop",
                            kind="stream_reconnecting",
                            message="模拟断流已恢复",
                            level="info",
                            active=False,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning("Sim drop recovery failed: %s", exc)

            self._drop_task = asyncio.get_running_loop().create_task(_recover())

    async def shutdown(self) -> None:
        """Cleanly terminate all background tasks, FFmpeg pipes, and browser contexts."""
        await self.disconnect()
