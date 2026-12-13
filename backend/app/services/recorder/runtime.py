"""RecordRuntime: stream discovery, single-process FLV relay, master writing, and real-time slicing.

Manages (SPEC 4.2, 4.3, 4.4):
- Connection lifecycle: ``idle`` -> ``connecting`` -> ``previewing`` -> ``reconnecting`` / ``ended``
- Orthogonal record state (``stopped`` <-> ``recording``) with 0-restart start/stop recording
- Single ``FlvParser`` decoding chunks from ``IngestPipe`` and fanning out to ``StreamHub``
  and ``FlvMasterWriter`` (3 s GOP prebuffer + PTS 0-rebasing + async disk I/O)
- Atomic ``start_record``, ``cut``, ``reset_cursor``, ``stop_record`` serialized by ``_op_lock``
- Bounded async ``ClipSlicer`` worker pool, ``session.json`` persistence, and disk protection
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections import deque
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import aiosqlite

from app.config import AppConfig
from app.core.clock import SHANGHAI_TZ, Clock, format_utc_iso, get_clock
from app.core.events import EventBus
from app.core.ids import new_id
from app.core.paths import disk_free_gb
from app.repositories import clips_repo, params_repo, rooms_repo, sessions_repo
from app.schemas import ws_console
from app.schemas.models import (
    ClipModel,
    ConnectionState,
    ConnectResponse,
    GapModel,
    MarkModel,
    PurgeRawResponse,
    RecordStartResponse,
    RecordState,
    RecordStopResponse,
    ResetCursorResponse,
    SessionSnapshotModel,
    SliceMode,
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
from app.services.media.master_writer import FlvMasterWriter
from app.services.media.slicer import ClipSlicer, RawPartSliceInput, SliceJob

log = logging.getLogger("record_runtime")

AdapterFactory = Callable[[str], PlatformAdapter]
PipeFactory = Callable[[], IngestPipe]
TagSink = Callable[[bytes | None, Sequence[FlvTag]], None]
DiskFreeFn = Callable[[Path | str], float]

_UNSAFE_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\s]+')
_MULTI_UNDERSCORE_RE = re.compile(r"_+")


class RecorderStateError(RuntimeError):
    """Raised when an operation is invalid for the current connection/recording state."""


class ClipTooShortError(ValueError):
    """Raised when a requested clip segment is shorter than ``min_clip_sec``."""


class InsufficientDiskSpaceError(RuntimeError):
    """Raised when free disk space is below ``disk_stop_gb``."""


class ResourceNotFoundError(LookupError):
    """Raised when a requested session or clip does not exist."""


class PathSecurityError(PermissionError):
    """Raised when a path escapes the configured recordings root directory."""


def sanitize_filename_component(text: str, *, fallback: str, max_len: int = 32) -> str:
    """Sanitize a room title, room ID, or clip title for safe cross-platform path usage."""
    cleaned = _UNSAFE_PATH_CHARS_RE.sub("_", text.strip())
    cleaned = _MULTI_UNDERSCORE_RE.sub("_", cleaned).strip("._-")
    if not cleaned:
        return fallback
    return cleaned[:max_len].rstrip("._-") or fallback


def format_ms_hms(ms: int) -> str:
    """Format milliseconds as ``HHMMSS`` for clip filenames (e.g. ``000215``)."""
    total_sec = max(0, int(ms) // 1000)
    hours = total_sec // 3600
    minutes = (total_sec % 3600) // 60
    seconds = total_sec % 60
    return f"{hours:02d}{minutes:02d}{seconds:02d}"


def build_session_dir_name(
    started_at: datetime,
    *,
    room_title: str,
    room_id: str,
    session_id: str,
) -> str:
    """Build ``YYYY-MM-DD_HHMMSS_<安全房间名>_<room_id>_<ULID前8位>`` directory name."""
    ts_str = started_at.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d_%H%M%S")
    safe_title = sanitize_filename_component(room_title, fallback="room", max_len=32)
    safe_room = sanitize_filename_component(room_id, fallback="unknown", max_len=40)
    ulid_part = session_id.split("_", 1)[-1][:8]
    return f"{ts_str}_{safe_title}_{safe_room}_{ulid_part}"


def resolve_safe_subpath(root: Path, *parts: str) -> Path:
    """Resolve a path strictly inside ``root``; rejects absolute segments or ``..`` traversal."""
    root_resolved = root.resolve()
    if not parts:
        raise PathSecurityError("路径参数不能为空")
    for raw_part in parts:
        if not raw_part or raw_part in (".", ".."):
            raise PathSecurityError(f"非法路径片段：{raw_part!r}")
        p = Path(raw_part)
        if p.is_absolute() or ".." in p.parts:
            raise PathSecurityError(f"检测到越权路径：{raw_part!r}")
    candidate = root_resolved.joinpath(*parts).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise PathSecurityError(f"路径超出录像根目录：{candidate}")
    return candidate


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_name(f".{path.name}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def _read_existing_session_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


class RecordRuntime:
    """Single-room livestream preview, master recording, and asynchronous slicing coordinator."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        events: EventBus,
        clock: Clock | None = None,
        *,
        config: AppConfig,
        adapter_factory: AdapterFactory | None = None,
        pipe_factory: PipeFactory | None = None,
        disk_free_fn: DiskFreeFn = disk_free_gb,
        first_data_timeout_sec: float = 8.0,
        tick_interval_sec: float = 0.5,
        disk_check_interval_sec: float = 10.0,
        slicer_concurrency: int = 2,
    ) -> None:
        self.conn = conn
        self.events = events
        self.clock: Clock = clock or get_clock()
        self.config = config
        self._adapter_factory = adapter_factory
        self._pipe_factory = pipe_factory or IngestPipe
        self._disk_free_fn = disk_free_fn
        self._first_data_timeout_sec = max(1.0, first_data_timeout_sec)
        self._tick_interval_sec = max(0.1, tick_interval_sec)
        self._disk_check_interval_sec = max(0.5, disk_check_interval_sec)

        self.stream_hub = StreamHub(max_buffer_sec=2.0, now=self.clock.monotonic)
        self.master_writer = FlvMasterWriter(prebuffer_gop_sec=3.0)
        self.slicer = ClipSlicer(
            conn=conn,
            clock=self.clock,
            on_clip_updated=self._on_clip_updated,
            max_concurrency=slicer_concurrency,
        )

        self._op_lock = asyncio.Lock()
        self._session_json_lock = asyncio.Lock()
        self._tag_sinks: list[TagSink] = []
        self.add_tag_sink(self.master_writer.on_parsed_tags)

        self._connection_state: ConnectionState = "idle"
        self._record_state: RecordState = "stopped"
        self._platform: str = "sim" if config.is_sim else "douyin"
        self._room_id: str | None = None
        self._room_ref: str | None = None
        self._room_title: str = ""
        self._stream_meta: StreamMeta | None = None
        self._source: IngestSource | None = None
        self._session_id: str | None = None
        self._session_dir: Path | None = None
        self._session_dir_rel: str | None = None
        self._active_part_id: str | None = None
        self._active_part_index: int = 0
        self._active_part_file_name: str = ""
        self._active_part_logical_start_ms: int = 0
        self._record_mono_start: float | None = None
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
        self._recordings_root: Path = (config.data_root / "recordings").resolve()
        self._slice_mode: SliceMode = "copy"
        self._min_clip_sec: float = 1.0
        self._auto_export_tail: bool = True
        self._prebuffer_gop_sec: float = 3.0
        self._disk_warn_gb: float = 5.0
        self._disk_stop_gb: float = 1.0
        self._last_disk_check_mono: float = 0.0
        self._disk_warn_active: bool = False

    def add_tag_sink(self, sink: TagSink) -> None:
        """Register an additional consumer of parsed FLV tags."""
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

    @property
    def recordings_root(self) -> Path:
        return self._recordings_root

    async def refresh_settings_cache(self) -> None:
        params = await params_repo.get_all_params(self.conn, data_root=self.config.data_root)
        self._recordings_root = params_repo.resolve_recordings_dir(
            params, data_root=self.config.data_root
        )
        raw_mode = str(params.get("slice_mode", "copy"))
        self._slice_mode = "smart_cut" if raw_mode == "smart_cut" else "copy"
        self._min_clip_sec = float(params.get("min_clip_sec", 1.0))
        self._auto_export_tail = bool(params.get("auto_export_tail", True))
        self._prebuffer_gop_sec = float(params.get("prebuffer_gop_sec", 3.0))
        self.master_writer.set_prebuffer_sec(self._prebuffer_gop_sec)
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

    def _current_record_ms(self) -> int:
        """Compute monotonically non-decreasing logical elapsed ms for the active recording."""
        if self.master_writer.has_written_media:
            candidate = self.master_writer.current_logical_ms()
        elif self._record_mono_start is not None:
            candidate = max(
                0, int(round((self.clock.monotonic() - self._record_mono_start) * 1000))
            )
        else:
            candidate = self._elapsed_ms
        return max(self._elapsed_ms, candidate)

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

    def _publish_mark_added(self, mark: MarkModel) -> None:
        ev = ws_console.MarkAddedEvent(mark=mark, cursor_ms=self._cursor_ms)
        self.events.publish("mark_added", ws_console.frame_data(ev))

    def _publish_clip_updated(self, clip: ClipModel) -> None:
        ev = ws_console.ClipUpdatedEvent(clip=clip)
        self.events.publish("clip_updated", ws_console.frame_data(ev))

    def snapshot(self) -> SessionSnapshotModel:
        free_gb = self._disk_free_fn(self._recordings_root)
        elapsed_ms = (
            self._current_record_ms()
            if self._record_state == "recording" and self.master_writer.has_written_media
            else self._elapsed_ms
        )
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
            elapsed_ms=elapsed_ms,
            cursor_ms=self._cursor_ms,
            current_segment_ms=max(0, elapsed_ms - self._cursor_ms),
            bitrate_bps=self._compute_bitrate_bps(),
            disk_free_gb=free_gb,
            disk_warning=free_gb < self._disk_warn_gb,
            marks=list(self._marks),
            gaps=list(self._gaps),
            clips=list(self._clips),
            last_error=self._last_error,
        )

    async def _write_session_json(self, session_id: str) -> None:
        async with self._session_json_lock:
            session = await sessions_repo.get_session(self.conn, session_id)
            if session is None:
                return
            try:
                session_dir = resolve_safe_subpath(
                    self._recordings_root, str(session["dir_rel_path"])
                )
            except PathSecurityError:
                log.warning("Refusing to write session.json for unsafe path: %s", session)
                return
            if not session_dir.is_dir():
                return

            raw_parts = await sessions_repo.list_raw_parts(self.conn, session_id)
            clips = await clips_repo.list_clips(self.conn, session_id)
            json_path = session_dir / "session.json"

            if session_id == self._session_id:
                marks_data = [m.model_dump(mode="json") for m in self._marks]
                gaps_data = [g.model_dump(mode="json") for g in self._gaps]
            else:
                existing = await asyncio.to_thread(_read_existing_session_json, json_path)
                raw_marks = existing.get("marks")
                raw_gaps = existing.get("gaps")
                marks_data = raw_marks if isinstance(raw_marks, list) else []
                gaps_data = raw_gaps if isinstance(raw_gaps, list) else []

            payload: dict[str, Any] = {
                "schema_version": 1,
                "session": session,
                "raw_parts": raw_parts,
                "marks": marks_data,
                "gaps": gaps_data,
                "clips": clips,
            }
            try:
                await asyncio.to_thread(_write_json_atomic, json_path, payload)
            except OSError as exc:
                log.warning("Failed writing session.json at %s: %s", json_path, exc)

    def _upsert_runtime_clip(self, clip: ClipModel) -> None:
        if clip.session_id != self._session_id:
            return
        for idx, existing in enumerate(self._clips):
            if existing.id == clip.id:
                self._clips[idx] = clip
                return
        self._clips.append(clip)
        self._clips.sort(key=lambda c: c.seq_no, reverse=True)

    async def _on_clip_updated(self, clip: ClipModel) -> None:
        self._upsert_runtime_clip(clip)
        await self._write_session_json(clip.session_id)
        self._publish_clip_updated(clip)

    async def _build_slice_parts(
        self,
        session_id: str,
        session_dir: Path,
    ) -> tuple[RawPartSliceInput, ...]:
        part_rows = await sessions_repo.list_raw_parts(self.conn, session_id)
        raw_dir = session_dir / "raw"
        inputs: list[RawPartSliceInput] = []
        for row in part_rows:
            file_path = resolve_safe_subpath(raw_dir, str(row["file_name"]))
            kfs = tuple(int(k) for k in row.get("keyframes_ms", []))
            inputs.append(
                RawPartSliceInput(
                    part_index=int(row["part_index"]),
                    file_path=file_path,
                    logical_start_ms=int(row["logical_start_ms"]),
                    logical_end_ms=int(row["logical_end_ms"]),
                    keyframes_ms=kfs,
                )
            )
        return tuple(inputs)

    async def _create_and_enqueue_clip_unlocked(
        self,
        *,
        start_ms: int,
        end_ms: int,
        add_mark: bool,
    ) -> ClipModel:
        assert self._session_id is not None
        assert self._session_dir is not None
        assert self._stream_meta is not None

        seq_no = await clips_repo.next_seq_no(self.conn, self._session_id)
        file_name = f"{seq_no:03d}_{format_ms_hms(start_ms)}-{format_ms_hms(end_ms)}.mp4"
        parts = await self._build_slice_parts(self._session_id, self._session_dir)

        clip_dict = await clips_repo.create_clip(
            self.conn,
            session_id=self._session_id,
            seq_no=seq_no,
            start_ms=start_ms,
            end_ms=end_ms,
            file_name=file_name,
            mode=self._slice_mode,
            status="queued",
            clock=self.clock,
        )
        clip_model = ClipModel.model_validate(clip_dict)
        self._upsert_runtime_clip(clip_model)

        mark: MarkModel | None = None
        if add_mark:
            mark = MarkModel(
                id=new_id("mrk"),
                kind="cut",
                ts_ms=end_ms,
                clip_id=clip_model.id,
            )
            self._marks.append(mark)

        self._cursor_ms = end_ms
        await self._write_session_json(self._session_id)

        if mark is not None:
            self._publish_mark_added(mark)
        self._publish_clip_updated(clip_model)

        output_mp4 = resolve_safe_subpath(self._session_dir / "clips", file_name)
        self.slicer.enqueue(
            SliceJob(
                clip_id=clip_model.id,
                session_id=self._session_id,
                start_ms=start_ms,
                end_ms=end_ms,
                parts=parts,
                output_mp4_path=output_mp4,
                video_codec=self._stream_meta.video_codec,
                mode=self._slice_mode,
            )
        )
        return clip_model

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

    async def _check_disk_space_during_record(self, free_gb: float) -> None:
        if free_gb < self._disk_stop_gb:
            log.error(
                "Disk space critically low (%.2f GB < %.2f GB); auto-stopping recording",
                free_gb,
                self._disk_stop_gb,
            )
            with contextlib.suppress(RecorderStateError):
                await self.stop_record(export_tail=None)
            self._disk_warn_active = True
            self._publish_alert(
                alert_id="disk_space",
                kind="disk_space_exhausted",
                message=(
                    f"磁盘剩余空间不足（{free_gb:.2f} GB < {self._disk_stop_gb:g} GB），"
                    "已自动停止录制并保留已完成切片"
                ),
                level="error",
                active=True,
            )
        elif free_gb < self._disk_warn_gb:
            if not self._disk_warn_active:
                self._disk_warn_active = True
                self._publish_alert(
                    alert_id="disk_space",
                    kind="disk_space_low",
                    message=f"磁盘剩余空间偏低（仅剩 {free_gb:.2f} GB），请及时清理空间",
                    level="warning",
                    active=True,
                )
        elif self._disk_warn_active:
            self._disk_warn_active = False
            self._publish_alert(
                alert_id="disk_space",
                kind="disk_space_low",
                message="磁盘剩余空间已恢复正常",
                level="info",
                active=False,
            )

    async def _tick_loop(self) -> None:
        try:
            while self._connection_state in ("previewing", "reconnecting"):
                await asyncio.sleep(self._tick_interval_sec)
                if self._connection_state not in ("previewing", "reconnecting"):
                    break
                if self._record_state == "recording" and self.master_writer.has_written_media:
                    self._elapsed_ms = max(
                        self._elapsed_ms, self.master_writer.current_logical_ms()
                    )

                free_gb = self._disk_free_fn(self._recordings_root)
                tick = ws_console.RecordTickEvent(
                    elapsed_ms=self._elapsed_ms,
                    cursor_ms=self._cursor_ms,
                    current_segment_ms=max(0, self._elapsed_ms - self._cursor_ms),
                    bitrate_bps=self._compute_bitrate_bps(),
                    disk_free_gb=free_gb,
                )
                self.events.publish("record_tick", ws_console.frame_data(tick))

                now_mono = self.clock.monotonic()
                if (
                    self._record_state == "recording"
                    and now_mono - self._last_disk_check_mono >= self._disk_check_interval_sec
                ):
                    self._last_disk_check_mono = now_mono
                    await self._check_disk_space_during_record(free_gb)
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

    async def _stop_record_unlocked(
        self,
        *,
        export_tail: bool | None = None,
        ended: bool = False,
    ) -> RecordStopResponse:
        if (
            self._record_state != "recording"
            or self._session_id is None
            or self._session_dir is None
        ):
            raise RecorderStateError("当前未在录制中")

        sid = self._session_id
        part_id = self._active_part_id
        part_logical_start = self._active_part_logical_start_ms
        had_written_media = self.master_writer.has_written_media

        dur_ms, size_bytes, keyframes_ms = await self.master_writer.stop_part()
        end_ms = max(self._elapsed_ms, part_logical_start + dur_ms)
        if not had_written_media and dur_ms == 0 and self._record_mono_start is not None:
            mono_ms = max(
                0, int(round((self.clock.monotonic() - self._record_mono_start) * 1000))
            )
            end_ms = max(end_ms, mono_ms)
        self._elapsed_ms = end_ms

        if part_id is not None:
            part_duration = max(dur_ms, end_ms - part_logical_start)
            await sessions_repo.update_raw_part(
                self.conn,
                part_id,
                logical_end_ms=part_logical_start + part_duration,
                duration_ms=part_duration,
                size_bytes=size_bytes,
                keyframes_ms=keyframes_ms,
            )

        should_export_tail = self._auto_export_tail if export_tail is None else export_tail
        min_clip_ms = int(round(self._min_clip_sec * 1000))
        tail_clip: ClipModel | None = None
        if should_export_tail and end_ms - self._cursor_ms >= min_clip_ms and size_bytes > 0:
            tail_clip = await self._create_and_enqueue_clip_unlocked(
                start_ms=self._cursor_ms,
                end_ms=end_ms,
                add_mark=False,
            )

        ended_iso = format_utc_iso(self.clock.now())
        final_status = "ended" if ended else "stopped"
        await sessions_repo.update_session(
            self.conn,
            sid,
            status=final_status,
            duration_ms=end_ms,
            ended_at=ended_iso,
            clock=self.clock,
        )

        self._record_state = "stopped"
        self._active_part_id = None
        self._record_mono_start = None
        await self._write_session_json(sid)
        self._publish_session_state()

        return RecordStopResponse(
            session_id=sid,
            tail_clip=tail_clip,
            snapshot=self.snapshot(),
        )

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
        self.master_writer.reset()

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
        self._session_dir = None
        self._session_dir_rel = None
        self._active_part_id = None
        self._active_part_index = 0
        self._active_part_file_name = ""
        self._active_part_logical_start_ms = 0
        self._record_mono_start = None
        self._elapsed_ms = 0
        self._cursor_ms = 0
        self._marks.clear()
        self._gaps.clear()
        self._clips.clear()
        self._disk_warn_active = False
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
            if self._record_state == "recording":
                await self._stop_record_unlocked(export_tail=None, ended=False)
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

    async def start_record(self) -> RecordStartResponse:
        """Start streaming FLV master recording without restarting ingest or StreamHub."""
        async with self._op_lock:
            await self.refresh_settings_cache()
            if (
                self._connection_state != "previewing"
                or self._stream_meta is None
                or self._room_id is None
                or self._room_ref is None
            ):
                raise RecorderStateError("请先连接直播间进入预览状态后再开始录制")
            if self._record_state != "stopped":
                raise RecorderStateError("当前已在录制中")

            free_gb = self._disk_free_fn(self._recordings_root)
            if free_gb < self._disk_stop_gb:
                raise InsufficientDiskSpaceError(
                    f"磁盘剩余空间仅 {free_gb:.2f} GB，低于硬停阈值 "
                    f"{self._disk_stop_gb:g} GB，无法开始录制"
                )

            session_id = new_id("ses")
            started_dt = self.clock.now()
            dir_rel_path = build_session_dir_name(
                started_dt,
                room_title=self._room_title,
                room_id=self._room_id,
                session_id=session_id,
            )
            self._recordings_root.mkdir(parents=True, exist_ok=True)
            session_dir = resolve_safe_subpath(self._recordings_root, dir_rel_path)
            (session_dir / "raw").mkdir(parents=True, exist_ok=True)
            (session_dir / "clips").mkdir(parents=True, exist_ok=True)

            meta = self._stream_meta
            await sessions_repo.create_session(
                self.conn,
                session_id=session_id,
                platform=self._platform,
                room_id=self._room_id,
                room_ref=self._room_ref,
                room_title=self._room_title,
                dir_rel_path=dir_rel_path,
                orientation=meta.orientation,
                width=meta.display_width,
                height=meta.display_height,
                coded_width=meta.coded_width,
                coded_height=meta.coded_height,
                rotation=meta.rotation,
                fps=meta.fps,
                video_codec=meta.video_codec,
                audio_codec=meta.audio_codec,
                quality_label=meta.quality_label,
                status="recording",
                clock=self.clock,
            )

            part_file_name = "part_001.flv"
            part_row = await sessions_repo.create_raw_part(
                self.conn,
                session_id=session_id,
                part_index=1,
                file_name=part_file_name,
                logical_start_ms=0,
                gap_before_ms=0,
                clock=self.clock,
            )

            part_path = session_dir / "raw" / part_file_name
            await self.master_writer.start_part(part_path, logical_start_ms=0)

            self._record_state = "recording"
            self._session_id = session_id
            self._session_dir = session_dir
            self._session_dir_rel = dir_rel_path
            self._active_part_id = str(part_row["id"])
            self._active_part_index = 1
            self._active_part_file_name = part_file_name
            self._active_part_logical_start_ms = 0
            self._record_mono_start = self.clock.monotonic()
            self._elapsed_ms = 0
            self._cursor_ms = 0
            self._marks.clear()
            self._gaps.clear()
            self._clips.clear()
            self._last_disk_check_mono = self.clock.monotonic()
            self._disk_warn_active = False

            await self._write_session_json(session_id)
            self._publish_session_state()

            # Explicitly return a zeroed start snapshot (prebuffer frames are written
            # to part_001.flv immediately for instant keyframe alignment).
            snap = self.snapshot().model_copy(
                update={"elapsed_ms": 0, "cursor_ms": 0, "current_segment_ms": 0}
            )
            return RecordStartResponse(session_id=session_id, snapshot=snap)

    async def cut(self) -> ClipModel:
        """Mark a cut point at ``now_ms``, advance ``cursor_ms``, and enqueue lossless slicing."""
        async with self._op_lock:
            if (
                self._record_state != "recording"
                or self._session_id is None
                or self._session_dir is None
                or self._stream_meta is None
            ):
                raise RecorderStateError("当前未在录制中，无法切片")

            now_ms = self._current_record_ms()
            self._elapsed_ms = max(self._elapsed_ms, now_ms)

            min_clip_ms = int(round(self._min_clip_sec * 1000))
            if now_ms - self._cursor_ms < min_clip_ms:
                raise ClipTooShortError(
                    f"当前片段不足 {self._min_clip_sec:g} 秒，请稍后再切"
                )

            await self.master_writer.flush()

            if self._active_part_id is not None:
                flushed_dur = max(
                    self.master_writer.duration_ms,
                    now_ms - self._active_part_logical_start_ms,
                )
                await sessions_repo.update_raw_part(
                    self.conn,
                    self._active_part_id,
                    logical_end_ms=self._active_part_logical_start_ms + flushed_dur,
                    duration_ms=flushed_dur,
                    size_bytes=self.master_writer.size_bytes,
                    keyframes_ms=self.master_writer.keyframes_ms,
                )

            return await self._create_and_enqueue_clip_unlocked(
                start_ms=self._cursor_ms,
                end_ms=now_ms,
                add_mark=True,
            )

    async def reset_cursor(self) -> ResetCursorResponse:
        """Advance ``cursor_ms`` to ``now_ms`` without creating a clip (skip mark)."""
        async with self._op_lock:
            if self._record_state != "recording" or self._session_id is None:
                raise RecorderStateError("当前未在录制中，无法重置起点")

            now_ms = self._current_record_ms()
            self._elapsed_ms = max(self._elapsed_ms, now_ms)

            mark = MarkModel(
                id=new_id("mrk"),
                kind="skip",
                ts_ms=now_ms,
                clip_id=None,
            )
            self._marks.append(mark)
            self._cursor_ms = now_ms

            await self._write_session_json(self._session_id)
            self._publish_mark_added(mark)
            return ResetCursorResponse(mark=mark, cursor_ms=self._cursor_ms)

    async def stop_record(
        self,
        export_tail: bool | None = None,
        *,
        ended: bool = False,
    ) -> RecordStopResponse:
        """Stop recording (keeping live preview intact) and optionally export the tail segment."""
        async with self._op_lock:
            return await self._stop_record_unlocked(export_tail=export_tail, ended=ended)

    async def retry_clip(self, clip_id: str) -> ClipModel:
        """Re-enqueue a ``failed`` clip for asynchronous FFmpeg export."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")
        if clip["status"] != "failed":
            raise RecorderStateError("仅支持重试失败状态的切片")

        session = await sessions_repo.get_session(self.conn, str(clip["session_id"]))
        if session is None:
            raise ResourceNotFoundError(f"未找到所属场次 {clip['session_id']}")
        if session["raw_purged"]:
            raise RecorderStateError("该场次母带已清理，无法重试切片")

        await self.refresh_settings_cache()
        session_dir = resolve_safe_subpath(self._recordings_root, str(session["dir_rel_path"]))
        parts = await self._build_slice_parts(str(session["id"]), session_dir)
        output_mp4 = resolve_safe_subpath(session_dir / "clips", str(clip["file_name"]))

        updated = await clips_repo.update_clip(
            self.conn,
            clip_id,
            status="queued",
            clear_error=True,
            clock=self.clock,
        )
        assert updated is not None
        clip_model = ClipModel.model_validate(updated)
        await self._on_clip_updated(clip_model)

        mode: SliceMode = "smart_cut" if clip["mode"] == "smart_cut" else "copy"
        self.slicer.enqueue(
            SliceJob(
                clip_id=clip_model.id,
                session_id=clip_model.session_id,
                start_ms=clip_model.start_ms,
                end_ms=clip_model.end_ms,
                parts=parts,
                output_mp4_path=output_mp4,
                video_codec=str(session["video_codec"]),
                mode=mode,
            )
        )
        return clip_model

    async def resolve_session_directory(self, session_id: str) -> Path:
        """Resolve and validate the on-disk directory for ``session_id``."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")
        await self.refresh_settings_cache()
        session_dir = resolve_safe_subpath(self._recordings_root, str(session["dir_rel_path"]))
        if not session_dir.is_dir():
            raise ResourceNotFoundError(f"场次目录不存在：{session_dir.name}")
        return session_dir

    async def resolve_clip_file(
        self,
        clip_id: str,
        *,
        kind: Literal["media", "thumb"] = "media",
    ) -> tuple[dict[str, Any], Path]:
        """Resolve and validate a clip's ``.mp4`` or ``.jpg`` path inside ``recordings_dir``."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")
        session = await sessions_repo.get_session(self.conn, str(clip["session_id"]))
        if session is None:
            raise ResourceNotFoundError(f"未找到所属场次 {clip['session_id']}")
        await self.refresh_settings_cache()
        session_dir = resolve_safe_subpath(self._recordings_root, str(session["dir_rel_path"]))
        name = str(clip["file_name"]) if kind == "media" else (clip["thumb_name"] or "")
        if not name:
            msg = "切片缩略图尚未生成" if kind == "thumb" else "切片文件不存在"
            raise ResourceNotFoundError(msg)
        target = resolve_safe_subpath(session_dir / "clips", str(name))
        if not target.is_file():
            raise ResourceNotFoundError(f"切片文件不存在：{target.name}")
        return clip, target

    async def update_clip_metadata(
        self,
        clip_id: str,
        *,
        title: str,
        rename_file: bool = False,
    ) -> ClipModel:
        """Update clip title (and optionally rename ``.mp4`` / ``.jpg`` on disk)."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")
        session = await sessions_repo.get_session(self.conn, str(clip["session_id"]))
        if session is None:
            raise ResourceNotFoundError(f"未找到所属场次 {clip['session_id']}")

        cleaned_title = title.strip()
        new_file_name: str | None = None
        new_thumb_name: str | None = None

        if rename_file and cleaned_title and clip["status"] == "ready":
            await self.refresh_settings_cache()
            session_dir = resolve_safe_subpath(self._recordings_root, str(session["dir_rel_path"]))
            clips_dir = session_dir / "clips"
            safe_stem = sanitize_filename_component(cleaned_title, fallback="clip", max_len=64)
            candidate_mp4_name = f"{int(clip['seq_no']):03d}_{safe_stem}.mp4"
            old_mp4 = resolve_safe_subpath(clips_dir, str(clip["file_name"]))
            new_mp4 = resolve_safe_subpath(clips_dir, candidate_mp4_name)
            if old_mp4 != new_mp4 and old_mp4.is_file() and not new_mp4.exists():
                os.replace(old_mp4, new_mp4)
                new_file_name = candidate_mp4_name
                if clip["thumb_name"]:
                    old_thumb = resolve_safe_subpath(clips_dir, str(clip["thumb_name"]))
                    candidate_thumb_name = f"{new_mp4.stem}.jpg"
                    new_thumb = resolve_safe_subpath(clips_dir, candidate_thumb_name)
                    if old_thumb.is_file() and not new_thumb.exists():
                        os.replace(old_thumb, new_thumb)
                        new_thumb_name = candidate_thumb_name

        updated = await clips_repo.update_clip(
            self.conn,
            clip_id,
            title=cleaned_title,
            file_name=new_file_name,
            thumb_name=new_thumb_name,
            clock=self.clock,
        )
        assert updated is not None
        clip_model = ClipModel.model_validate(updated)
        await self._on_clip_updated(clip_model)
        return clip_model

    async def delete_clip(self, clip_id: str) -> None:
        """Remove a clip's ``.mp4`` + ``.jpg`` files and its DB row."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")
        session_id = str(clip["session_id"])
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is not None:
            await self.refresh_settings_cache()
            try:
                session_dir = resolve_safe_subpath(
                    self._recordings_root, str(session["dir_rel_path"])
                )
                clips_dir = session_dir / "clips"
                mp4_path = resolve_safe_subpath(clips_dir, str(clip["file_name"]))
                with contextlib.suppress(OSError):
                    mp4_path.unlink()
                if clip["thumb_name"]:
                    thumb_path = resolve_safe_subpath(clips_dir, str(clip["thumb_name"]))
                    with contextlib.suppress(OSError):
                        thumb_path.unlink()
            except PathSecurityError:
                log.warning("Skipped file deletion due to unsafe path for clip %s", clip_id)

        await clips_repo.delete_clip(self.conn, clip_id)
        if session_id == self._session_id:
            self._clips = [c for c in self._clips if c.id != clip_id]
        await self._write_session_json(session_id)

    async def purge_session_raw(self, session_id: str) -> PurgeRawResponse:
        """Delete ``raw/*.flv`` files for ``session_id`` while keeping all exported clips intact."""
        if self._record_state == "recording" and self._session_id == session_id:
            raise RecorderStateError("当前场次正在录制中，无法清理母带")

        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")

        await self.refresh_settings_cache()
        session_dir = resolve_safe_subpath(self._recordings_root, str(session["dir_rel_path"]))
        raw_dir = session_dir / "raw"

        freed_bytes = 0
        removed_files = 0
        if raw_dir.is_dir():
            for flv_file in sorted(raw_dir.glob("*.flv")):
                resolved = resolve_safe_subpath(raw_dir, flv_file.name)
                if resolved.is_file():
                    with contextlib.suppress(OSError):
                        freed_bytes += resolved.stat().st_size
                        resolved.unlink()
                        removed_files += 1

        parts = await sessions_repo.list_raw_parts(self.conn, session_id)
        for part in parts:
            await sessions_repo.update_raw_part(self.conn, str(part["id"]), size_bytes=0)

        await sessions_repo.update_session(
            self.conn,
            session_id,
            raw_purged=True,
            clock=self.clock,
        )
        await self._write_session_json(session_id)
        return PurgeRawResponse(
            session_id=session_id,
            freed_bytes=freed_bytes,
            removed_files=removed_files,
        )

    async def disconnect(self) -> SessionSnapshotModel:
        """Auto-stop active recording (saving tail), stop ingest pipe, and return idle snapshot."""
        async with self._op_lock:
            if self._record_state == "recording":
                await self._stop_record_unlocked(export_tail=None, ended=False)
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
        """Disconnect active room (saving active recording) and drain ClipSlicer workers."""
        await self.disconnect()
        await self.slicer.shutdown(wait_timeout_sec=10.0)
