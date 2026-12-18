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
import shutil
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import aiosqlite

from app.config import AppConfig
from app.core.clock import SHANGHAI_TZ, Clock, format_utc_iso, get_clock
from app.core.events import EventBus
from app.core.ids import new_id
from app.core.paths import disk_free_gb
from app.core.paths import recordings_dir as default_recordings_dir
from app.repositories import clips_repo, params_repo, rooms_repo, sessions_repo
from app.schemas import ws_console
from app.schemas.models import (
    ClipModel,
    ConnectionState,
    ConnectResponse,
    FilmstripThumbModel,
    GapModel,
    MarkModel,
    MasterExportStatus,
    Orientation,
    PurgeRawResponse,
    RecordStartResponse,
    RecordState,
    RecordStopResponse,
    ResetCursorResponse,
    SessionFilmstripResponseModel,
    SessionPreviewInfoModel,
    SessionSnapshotModel,
    SessionSummaryModel,
    SliceMode,
    SubtitleDetailModel,
    SubtitleFormat,
    SubtitleSegmentModel,
    SubtitleStatus,
    SubtitleTargetKind,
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
from app.services.media.browser_installer import BrowserInstaller
from app.services.media.flv import FlvParser, FlvTag, StreamHub
from app.services.media.ingest_pipe import IngestPipe
from app.services.media.master_writer import FlvMasterWriter
from app.services.media.model_downloader import AsrModelDownloader
from app.services.media.preview import (
    FILMSTRIP_DIR_NAME,
    PREVIEW_CACHE_DIR_NAME,
    ensure_preview_mp4,
    extract_frame_jpeg,
    generate_filmstrip,
)
from app.services.media.slicer import (
    ClipSlicer,
    RawPartSliceInput,
    SliceJob,
    SliceMappingError,
    export_master_mp4,
    map_interval_to_parts,
)
from app.services.media.subtitle_asr import (
    ProbFn,
    SubtitleAsrError,
    SubtitleJob,
    SubtitleJobResult,
    SubtitleWorker,
    TranscribeFn,
    is_valid_qwen_model_dir,
    read_transcript_json,
)

log = logging.getLogger("record_runtime")

AdapterFactory = Callable[[str], PlatformAdapter]
PipeFactory = Callable[[], IngestPipe]
TagSink = Callable[[bytes | None, Sequence[FlvTag]], None]
DiskFreeFn = Callable[[Path | str], float]

_UNSAFE_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\s]+')
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
DEFAULT_RECONNECT_BUDGET_SEC = 240.0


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
    ulid_part = session_id.split("_", 1)[-1][-8:]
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
        live_ended_poll_interval_sec: float = 2.0,
        reconnect_budget_sec: float = DEFAULT_RECONNECT_BUDGET_SEC,
        slicer_concurrency: int = 2,
        subtitle_transcribe_fn: TranscribeFn | None = None,
        subtitle_vad_prob_fn: ProbFn | None = None,
        subtitle_unload_idle_sec: float = 15.0,
        model_downloader: AsrModelDownloader | None = None,
        browser_installer: BrowserInstaller | None = None,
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
        self._live_ended_poll_interval_sec = max(0.1, live_ended_poll_interval_sec)
        self._reconnect_budget_sec = max(0.05, float(reconnect_budget_sec))

        self.stream_hub = StreamHub(max_buffer_sec=2.0, now=self.clock.monotonic)
        self.master_writer = FlvMasterWriter(prebuffer_gop_sec=3.0)
        self.slicer = ClipSlicer(
            conn=conn,
            clock=self.clock,
            on_clip_updated=self._on_slicer_clip_updated,
            max_concurrency=slicer_concurrency,
        )
        self.subtitle_worker = SubtitleWorker(
            on_update=self._on_subtitle_updated,
            unload_idle_sec=subtitle_unload_idle_sec,
            transcribe_fn=subtitle_transcribe_fn,
            vad_prob_fn=subtitle_vad_prob_fn,
        )
        if model_downloader is not None:
            model_downloader.bind_events(events)
            self.model_downloader = model_downloader
        else:
            self.model_downloader = AsrModelDownloader(events=events)
        if browser_installer is not None:
            browser_installer.bind_events(events)
            self.browser_installer = browser_installer
        else:
            self.browser_installer = BrowserInstaller(events=events)

        self._op_lock = asyncio.Lock()
        self._session_json_lock = asyncio.Lock()
        self._preview_mp4_locks: dict[str, asyncio.Lock] = {}
        self._filmstrip_locks: dict[str, asyncio.Lock] = {}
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
        self._watch_task: asyncio.Task[None] | None = None
        self._drop_task: asyncio.Task[None] | None = None
        self._sim_drop_active: bool = False
        self._master_export_tasks: dict[str, asyncio.Task[None]] = {}
        self._master_exporting_sessions: set[str] = set()

        self._bitrate_samples: deque[tuple[float, int]] = deque()
        self._recordings_root: Path = (config.data_root / "recordings").resolve()
        self._slice_mode: SliceMode = "copy"
        self._min_clip_sec: float = 1.0
        self._auto_export_tail: bool = True
        self._prebuffer_gop_sec: float = 3.0
        self._disk_warn_gb: float = 5.0
        self._disk_stop_gb: float = 1.0
        self._reconnect_backoff_sec: tuple[float, float] = (1.0, 30.0)
        self._raw_retention_days: int = 0
        self._asr_models_dir: Path = params_repo.default_asr_models_dir(config.data_root)
        self._asr_model_name: str = params_repo.DEFAULT_ASR_MODEL_NAME
        self._asr_hotwords: tuple[str, ...] = ()
        self._asr_auto_transcribe: bool = False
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
        raw_backoff = params.get("reconnect_backoff_sec", [1, 30])
        if isinstance(raw_backoff, (list, tuple)) and len(raw_backoff) == 2:
            lo = max(0.05, float(raw_backoff[0]))
            hi = max(lo, float(raw_backoff[1]))
            self._reconnect_backoff_sec = (lo, hi)
        else:
            self._reconnect_backoff_sec = (1.0, 30.0)
        self._raw_retention_days = max(0, int(params.get("raw_retention_days", 0)))
        self._asr_models_dir = params_repo.resolve_asr_models_dir(
            params, data_root=self.config.data_root
        )
        self._asr_model_name = str(
            params.get("asr_model_name") or params_repo.DEFAULT_ASR_MODEL_NAME
        )
        raw_hotwords = params.get("asr_hotwords", [])
        if isinstance(raw_hotwords, (list, tuple)):
            self._asr_hotwords = tuple(
                str(w).strip() for w in raw_hotwords if isinstance(w, str) and w.strip()
            )
        else:
            self._asr_hotwords = ()
        self._asr_auto_transcribe = bool(params.get("asr_auto_transcribe", False))

    def _resolve_session_dir(self, session: Mapping[str, Any]) -> Path:
        """Resolve a session's on-disk directory with ``base_dir`` isolation & legacy fallback."""
        dir_rel = str(session["dir_rel_path"])
        base_dir_str = str(session.get("base_dir") or "").strip()
        if base_dir_str:
            return resolve_safe_subpath(Path(base_dir_str).expanduser(), dir_rel)

        # Legacy sessions (empty base_dir): check current recordings_root first, then default root.
        primary = resolve_safe_subpath(self._recordings_root, dir_rel)
        if primary.is_dir():
            return primary
        fallback_root = default_recordings_dir(self.config.data_root)
        if fallback_root.resolve() != self._recordings_root.resolve():
            secondary = resolve_safe_subpath(fallback_root, dir_rel)
            if secondary.is_dir():
                return secondary
        return primary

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

    def _publish_mark_removed(self, session_id: str, mark_id: str) -> None:
        ev = ws_console.MarkRemovedEvent(session_id=session_id, mark_id=mark_id)
        self.events.publish("mark_removed", ws_console.frame_data(ev))

    def _get_preview_mp4_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._preview_mp4_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._preview_mp4_locks[session_id] = lock
        return lock

    def _get_filmstrip_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._filmstrip_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._filmstrip_locks[session_id] = lock
        return lock

    def _publish_clip_updated(self, clip: ClipModel) -> None:
        ev = ws_console.ClipUpdatedEvent(clip=clip)
        self.events.publish("clip_updated", ws_console.frame_data(ev))

    def _publish_session_master_updated(
        self,
        *,
        session_id: str,
        status: MasterExportStatus,
        mp4_name: str | None = None,
        error: str | None = None,
    ) -> None:
        ev = ws_console.SessionMasterUpdatedEvent(
            session_id=session_id,
            master_export_status=status,
            master_mp4_name=mp4_name,
            master_export_error=error,
        )
        self.events.publish("session_master_updated", ws_console.frame_data(ev))

    def _publish_subtitle_updated(
        self,
        *,
        target_kind: SubtitleTargetKind,
        target_id: str,
        session_id: str,
        subtitle_status: SubtitleStatus,
        subtitle_srt_name: str | None = None,
        subtitle_txt_name: str | None = None,
        subtitle_json_name: str | None = None,
        subtitle_error: str | None = None,
    ) -> None:
        ev = ws_console.SubtitleUpdatedEvent(
            target_kind=target_kind,
            target_id=target_id,
            session_id=session_id,
            subtitle_status=subtitle_status,
            subtitle_srt_name=subtitle_srt_name,
            subtitle_txt_name=subtitle_txt_name,
            subtitle_json_name=subtitle_json_name,
            subtitle_error=subtitle_error,
        )
        self.events.publish("subtitle_updated", ws_console.frame_data(ev))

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

    async def _write_session_json(
        self,
        session_id: str,
        *,
        marks_authoritative: bool = False,
    ) -> None:
        async with self._session_json_lock:
            session = await sessions_repo.get_session(self.conn, session_id)
            if session is None:
                return
            try:
                session_dir = self._resolve_session_dir(session)
            except PathSecurityError:
                log.warning("Refusing to write session.json for unsafe path: %s", session)
                return
            if not session_dir.is_dir():
                return

            raw_parts = await sessions_repo.list_raw_parts(self.conn, session_id)
            clips = await clips_repo.list_clips(self.conn, session_id)
            db_marks = await sessions_repo.list_session_marks(self.conn, session_id)
            json_path = session_dir / "session.json"

            existing: dict[str, Any] | None = None
            if db_marks:
                marks_data: list[Any] = [
                    MarkModel.model_validate(m).model_dump(mode="json") for m in db_marks
                ]
            elif session_id == self._session_id:
                marks_data = [m.model_dump(mode="json") for m in self._marks]
            elif marks_authoritative:
                marks_data = []
            else:
                existing = await asyncio.to_thread(_read_existing_session_json, json_path)
                raw_marks = existing.get("marks")
                marks_data = raw_marks if isinstance(raw_marks, list) else []

            if session_id == self._session_id:
                gaps_data: list[Any] = [g.model_dump(mode="json") for g in self._gaps]
            else:
                if existing is None:
                    existing = await asyncio.to_thread(_read_existing_session_json, json_path)
                raw_gaps = existing.get("gaps")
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

    async def _on_slicer_clip_updated(self, clip: ClipModel) -> None:
        await self._on_clip_updated(clip)
        if (
            clip.status == "ready"
            and clip.subtitle_status == "idle"
            and self._asr_auto_transcribe
        ):
            try:
                await self.transcribe_clip(clip.id)
            except Exception as exc:  # noqa: BLE001
                log.warning("Auto-transcribe enqueue failed for clip %s: %s", clip.id, exc)

    async def _on_subtitle_updated(self, result: SubtitleJobResult) -> None:
        job = result.job
        if job.target_kind == "clip":
            if result.status == "running":
                updated = await clips_repo.update_clip(
                    self.conn,
                    job.target_id,
                    subtitle_status="running",
                    clear_subtitle_error=True,
                    clock=self.clock,
                )
            elif result.status == "ready":
                updated = await clips_repo.update_clip(
                    self.conn,
                    job.target_id,
                    subtitle_status="ready",
                    subtitle_srt_name=result.srt_name,
                    subtitle_txt_name=result.txt_name,
                    subtitle_json_name=result.json_name,
                    clear_subtitle_error=True,
                    clock=self.clock,
                )
            else:
                updated = await clips_repo.update_clip(
                    self.conn,
                    job.target_id,
                    subtitle_status="failed",
                    subtitle_error=result.error or "字幕识别失败",
                    clock=self.clock,
                )
            if updated is None:
                return
            clip_model = ClipModel.model_validate(updated)
            await self._on_clip_updated(clip_model)
            self._publish_subtitle_updated(
                target_kind="clip",
                target_id=clip_model.id,
                session_id=clip_model.session_id,
                subtitle_status=clip_model.subtitle_status,
                subtitle_srt_name=clip_model.subtitle_srt_name,
                subtitle_txt_name=clip_model.subtitle_txt_name,
                subtitle_json_name=clip_model.subtitle_json_name,
                subtitle_error=clip_model.subtitle_error,
            )
            return

        if result.status == "running":
            updated_session = await sessions_repo.update_session(
                self.conn,
                job.target_id,
                master_subtitle_status="running",
                clear_master_subtitle_error=True,
                clock=self.clock,
            )
        elif result.status == "ready":
            updated_session = await sessions_repo.update_session(
                self.conn,
                job.target_id,
                master_subtitle_status="ready",
                master_subtitle_srt_name=result.srt_name,
                master_subtitle_txt_name=result.txt_name,
                master_subtitle_json_name=result.json_name,
                clear_master_subtitle_error=True,
                clock=self.clock,
            )
        else:
            updated_session = await sessions_repo.update_session(
                self.conn,
                job.target_id,
                master_subtitle_status="failed",
                master_subtitle_error=result.error or "整场字幕识别失败",
                clock=self.clock,
            )
        if updated_session is None:
            return
        await self._write_session_json(job.session_id)
        session_model = SessionSummaryModel.model_validate(updated_session)
        self._publish_subtitle_updated(
            target_kind="session",
            target_id=session_model.id,
            session_id=session_model.id,
            subtitle_status=session_model.master_subtitle_status,
            subtitle_srt_name=session_model.master_subtitle_srt_name,
            subtitle_txt_name=session_model.master_subtitle_txt_name,
            subtitle_json_name=session_model.master_subtitle_json_name,
            subtitle_error=session_model.master_subtitle_error,
        )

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
            mark_row = await sessions_repo.create_session_mark(
                self.conn,
                session_id=self._session_id,
                kind="cut",
                ts_ms=end_ms,
                clip_id=clip_model.id,
                clock=self.clock,
            )
            mark = MarkModel.model_validate(mark_row)
            self._marks.append(mark)
            self._marks.sort(key=lambda m: (m.ts_ms, m.id))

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
                bitrate_bps=self._stream_meta.bitrate_bps,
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
            log.warning(
                "Ingest pipe failed to start or timed out before first frame (rc=%s): %s",
                rc,
                stderr,
            )
            raise StreamDiscoveryError("直播画面加载超时，请检查网络后重新连接")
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
            try:
                await self.stop_record(export_tail=None)
            except RecorderStateError:
                pass
            except OSError as exc:
                log.error("OSError while stopping recording on low disk space: %s", exc)
            self._disk_warn_active = True
            self._publish_alert(
                alert_id="disk_space",
                kind="disk_space_exhausted",
                message=(
                    f"磁盘空间不足（剩余 {free_gb:.2f} GB），"
                    "已自动停止录制，已录内容和切片都已保存"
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
                    message=f"磁盘空间偏低（剩余 {free_gb:.2f} GB），建议及时清理空间",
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

                if self._record_state == "recording":
                    write_err = self.master_writer.error
                    if write_err is not None:
                        err_msg = "写入录像文件失败，已自动停止录制，请检查磁盘空间或保存路径权限"
                        log.error("Master writer error during recording: %s", write_err)
                        self._last_error = err_msg
                        try:
                            await self.stop_record(export_tail=None)
                        except RecorderStateError:
                            pass
                        except OSError as stop_exc:
                            log.error(
                                "OSError while stopping recording after disk write error: %s",
                                stop_exc,
                            )
                        self._publish_alert(
                            alert_id="disk_write_error",
                            kind="disk_write_error",
                            message=err_msg,
                            level="error",
                            active=True,
                        )
                    elif self.master_writer.has_written_media:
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

    async def _finalize_active_part_for_drop_unlocked(self) -> tuple[int, float]:
        """Close active recording part cleanly upon stream drop; return (gap_start_ms, mono)."""
        gap_start_mono = self.clock.monotonic()
        if self._record_state != "recording" or self._session_id is None:
            self.master_writer.reset()
            return 0, gap_start_mono

        part_id = self._active_part_id
        part_logical_start = self._active_part_logical_start_ms
        if part_id is not None:
            try:
                dur_ms, size_bytes, keyframes_ms = await self.master_writer.stop_part()
            except OSError as exc:
                log.error(
                    "OSError closing active master part %s during drop rollover: %s",
                    part_id,
                    exc,
                )
                dur_ms = self.master_writer.duration_ms
                size_bytes = self.master_writer.size_bytes
                keyframes_ms = self.master_writer.keyframes_ms
            part_end_ms = max(self._elapsed_ms, part_logical_start + dur_ms)
            self._elapsed_ms = part_end_ms
            part_duration = max(dur_ms, part_end_ms - part_logical_start)
            await sessions_repo.update_raw_part(
                self.conn,
                part_id,
                logical_end_ms=part_logical_start + part_duration,
                duration_ms=part_duration,
                size_bytes=size_bytes,
                keyframes_ms=keyframes_ms,
            )
            self._active_part_id = None

        self.master_writer.reset()
        await self._write_session_json(self._session_id)
        return self._elapsed_ms, gap_start_mono

    async def _open_reconnected_part_unlocked(
        self,
        *,
        gap_start_ms: int,
        gap_start_mono: float,
    ) -> None:
        """Record a stream-drop gap and start ``part_{N+1}.flv`` on recording reconnect."""
        if (
            self._record_state != "recording"
            or self._session_id is None
            or self._session_dir is None
        ):
            return

        gap_ms = max(1, int(round((self.clock.monotonic() - gap_start_mono) * 1000)))
        next_logical_start = gap_start_ms + gap_ms
        self._gaps.append(
            GapModel(
                start_ms=gap_start_ms,
                end_ms=next_logical_start,
                duration_ms=gap_ms,
            )
        )

        self._active_part_index += 1
        part_file_name = f"part_{self._active_part_index:03d}.flv"
        part_row = await sessions_repo.create_raw_part(
            self.conn,
            session_id=self._session_id,
            part_index=self._active_part_index,
            file_name=part_file_name,
            logical_start_ms=next_logical_start,
            gap_before_ms=gap_ms,
            clock=self.clock,
        )
        self._active_part_id = str(part_row["id"])
        self._active_part_file_name = part_file_name
        self._active_part_logical_start_ms = next_logical_start
        self._elapsed_ms = max(self._elapsed_ms, next_logical_start)

        part_path = self._session_dir / "raw" / part_file_name
        await self.master_writer.start_part(part_path, logical_start_ms=next_logical_start)
        await self._write_session_json(self._session_id)

    async def _handle_live_ended_unlocked(self, message: str) -> None:
        """Finalize recording (if active), stop ingest, and transition to ``ended``."""
        if self._record_state == "recording":
            try:
                await self._stop_record_unlocked(export_tail=None, ended=True)
            except RecorderStateError:
                pass
            except OSError as exc:
                log.error("OSError finalizing recording on live ended: %s", exc)
                self._record_state = "stopped"
                self._active_part_id = None
                self._record_mono_start = None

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

        self._connection_state = "ended"
        self._publish_session_state()
        self._publish_alert(
            alert_id="stream_reconnect",
            kind="stream_reconnecting",
            message="直播已结束",
            level="info",
            active=False,
        )
        self._publish_alert(
            alert_id="live_ended",
            kind="live_ended",
            message=message,
            level="info",
            active=True,
        )

    async def _handle_unexpected_drop(self, dropped_pipe: IngestPipe) -> None:
        """Handle real/unexpected pipe exit with exponential backoff reconnect & part rollover."""
        async with self._op_lock:
            if (
                self._pipe is not dropped_pipe
                or self._connection_state != "previewing"
                or self._sim_drop_active
            ):
                return

            await self._stop_pipe_and_pump()
            self.stream_hub.reset()
            gap_start_ms, gap_start_mono = await self._finalize_active_part_for_drop_unlocked()
            self._connection_state = "reconnecting"
            room_ref = self._room_ref
            adapter = self._adapter
            self._publish_session_state()
            self._publish_alert(
                alert_id="stream_reconnect",
                kind="stream_reconnecting",
                message="信号中断，正在第 1 次重连…",
                level="warning",
                active=True,
            )

        if adapter is None or not room_ref:
            async with self._op_lock:
                if self._connection_state == "reconnecting":
                    await self._handle_live_ended_unlocked("直播已结束，已自动保存全部片段")
            return

        min_backoff, max_backoff = self._reconnect_backoff_sec
        delay = max(0.05, min_backoff)
        budget_sec = max(0.05, self._reconnect_budget_sec)
        disconnect_clock_mono = gap_start_mono
        disconnect_wall_mono = time.monotonic()
        attempts = 0

        def _reconnect_elapsed() -> float:
            return max(
                0.0,
                self.clock.monotonic() - disconnect_clock_mono,
                time.monotonic() - disconnect_wall_mono,
            )

        while self._connection_state == "reconnecting" and self._adapter is adapter:
            live_ended = False
            with contextlib.suppress(Exception):
                live_ended = await adapter.check_live_ended()
            if live_ended:
                async with self._op_lock:
                    if self._connection_state == "reconnecting" and self._adapter is adapter:
                        await self._handle_live_ended_unlocked("直播已结束，已自动保存全部片段")
                return

            elapsed = _reconnect_elapsed()
            remaining = budget_sec - elapsed
            if attempts > 0 and remaining <= 0:
                async with self._op_lock:
                    if self._connection_state == "reconnecting" and self._adapter is adapter:
                        self._last_error = f"重连超时（已重试 {attempts} 次），请检查网络后重新连接"
                        await self._handle_live_ended_unlocked(
                            "直播可能已结束或网络中断，已自动保存已录内容和切片"
                        )
                return

            sleep_for = min(delay, remaining) if remaining > 0 else 0.0
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
            if self._connection_state != "reconnecting" or self._adapter is not adapter:
                return

            try:
                discovered = await adapter.discover(room_ref)
                new_pipe = await self._start_pipe_for_source(discovered.source)
            except LiveEndedError:
                async with self._op_lock:
                    if self._connection_state == "reconnecting" and self._adapter is adapter:
                        await self._handle_live_ended_unlocked("直播已结束，已自动保存全部片段")
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                attempts += 1
                elapsed = _reconnect_elapsed()
                log.warning(
                    "Stream reconnect attempt %d failed for %s (elapsed=%.1fs/%.1fs): %s",
                    attempts,
                    room_ref,
                    elapsed,
                    budget_sec,
                    exc,
                )
                ended_after_fail = False
                with contextlib.suppress(Exception):
                    ended_after_fail = await adapter.check_live_ended()
                if ended_after_fail or elapsed >= budget_sec:
                    async with self._op_lock:
                        if self._connection_state == "reconnecting" and self._adapter is adapter:
                            self._last_error = (
                                None
                                if ended_after_fail
                                else f"重连超时（已重试 {attempts} 次），请检查网络后重新连接"
                            )
                            msg = (
                                "直播已结束，已自动保存全部内容"
                                if ended_after_fail
                                else "直播可能已结束或网络中断，已自动保存已录内容和切片"
                            )
                            await self._handle_live_ended_unlocked(msg)
                    return

                delay = min(max_backoff, delay * 2.0)
                self._publish_alert(
                    alert_id="stream_reconnect",
                    kind="stream_reconnecting",
                    message=f"信号中断，正在第 {attempts + 1} 次重连…",
                    level="warning",
                    active=True,
                )
                continue

            async with self._op_lock:
                if self._connection_state != "reconnecting" or self._adapter is not adapter:
                    await new_pipe.stop()
                    return
                self._stream_meta = discovered.meta
                self._source = discovered.source
                self._pipe = new_pipe
                await self._open_reconnected_part_unlocked(
                    gap_start_ms=gap_start_ms,
                    gap_start_mono=gap_start_mono,
                )
                self._connection_state = "previewing"
                self._last_error = None
                self._pump_task = asyncio.get_running_loop().create_task(
                    self._pump_flv(new_pipe)
                )
                self._publish_session_state()
                self._publish_alert(
                    alert_id="stream_reconnect",
                    kind="stream_reconnecting",
                    message=(
                        "信号已恢复，录制继续"
                        if self._record_state == "recording"
                        else "信号已恢复"
                    ),
                    level="info",
                    active=False,
                )
            return

    async def _watch_stream_loop(self) -> None:
        """Supervise live ingest pipe exit and periodic ``check_live_ended()`` polling."""
        try:
            while self._connection_state in ("previewing", "reconnecting"):
                if self._sim_drop_active or self._connection_state != "previewing":
                    await asyncio.sleep(0.15)
                    continue

                pipe = self._pipe
                adapter = self._adapter
                if pipe is None:
                    await asyncio.sleep(0.15)
                    continue

                try:
                    await asyncio.wait_for(
                        pipe.exited.wait(),
                        timeout=self._live_ended_poll_interval_sec,
                    )
                except TimeoutError:
                    if (
                        adapter is not None
                        and self._connection_state == "previewing"
                        and not self._sim_drop_active
                    ):
                        ended = False
                        with contextlib.suppress(Exception):
                            ended = await adapter.check_live_ended()
                        if ended:
                            async with self._op_lock:
                                if (
                                    self._connection_state in ("previewing", "reconnecting")
                                    and self._adapter is adapter
                                ):
                                    await self._handle_live_ended_unlocked(
                                        "直播已结束，已自动保存全部片段"
                                    )
                            return
                    continue

                # Pipe exited
                if (
                    self._sim_drop_active
                    or self._pipe is not pipe
                    or self._connection_state != "previewing"
                ):
                    continue

                await self._handle_unexpected_drop(pipe)
                if self._connection_state not in ("previewing", "reconnecting"):
                    return
        except asyncio.CancelledError:
            raise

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

        size_bytes = 0
        if part_id is not None:
            try:
                dur_ms, size_bytes, keyframes_ms = await self.master_writer.stop_part()
            except OSError as exc:
                log.error("OSError closing master part %s during stop: %s", part_id, exc)
                dur_ms = self.master_writer.duration_ms
                size_bytes = self.master_writer.size_bytes
                keyframes_ms = self.master_writer.keyframes_ms
                if self._active_part_file_name:
                    part_path = self._session_dir / "raw" / self._active_part_file_name
                    with contextlib.suppress(OSError):
                        if part_path.is_file():
                            size_bytes = max(size_bytes, part_path.stat().st_size)
            end_ms = max(self._elapsed_ms, part_logical_start + dur_ms)
            if not had_written_media and dur_ms == 0 and self._record_mono_start is not None:
                mono_ms = max(
                    0, int(round((self.clock.monotonic() - self._record_mono_start) * 1000))
                )
                end_ms = max(end_ms, mono_ms)
            self._elapsed_ms = end_ms

            part_duration = max(dur_ms, end_ms - part_logical_start)
            await sessions_repo.update_raw_part(
                self.conn,
                part_id,
                logical_end_ms=part_logical_start + part_duration,
                duration_ms=part_duration,
                size_bytes=size_bytes,
                keyframes_ms=keyframes_ms,
            )
        else:
            # Recording stopped/ended while reconnecting after previous part was already closed.
            try:
                await self.master_writer.stop_part()
            except OSError as exc:
                log.error("OSError closing master writer during stop: %s", exc)
            end_ms = self._elapsed_ms

        has_raw_media = size_bytes > 0
        if not has_raw_media:
            existing_parts = await sessions_repo.list_raw_parts(self.conn, sid)
            has_raw_media = any(int(p["size_bytes"]) > 0 for p in existing_parts)

        should_export_tail = self._auto_export_tail if export_tail is None else export_tail
        min_clip_ms = int(round(self._min_clip_sec * 1000))
        tail_clip: ClipModel | None = None
        if should_export_tail and end_ms - self._cursor_ms >= min_clip_ms and has_raw_media:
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
        self._sim_drop_active = False
        current = asyncio.current_task()

        watch_task = self._watch_task
        self._watch_task = None
        if watch_task is not None and watch_task is not current and not watch_task.done():
            watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watch_task

        drop_task = self._drop_task
        self._drop_task = None
        if drop_task is not None and drop_task is not current and not drop_task.done():
            drop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await drop_task

        tick_task = self._tick_task
        self._tick_task = None
        if tick_task is not None and tick_task is not current and not tick_task.done():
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
            raise StreamDiscoveryError("请输入抖音直播间链接或房间号")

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

            saved_display_name = (
                (room_name or "").strip()
                or discovered.anchor_name.strip()
                or discovered.room_title.split(" - ", 1)[0].strip()
                or discovered.room_title
            )
            saved = await rooms_repo.upsert_room(
                self.conn,
                room_id=discovered.room_id,
                room_ref=discovered.room_ref,
                name=saved_display_name,
                platform=discovered.platform,
                overwrite_name=bool((room_name or "").strip() or discovered.anchor_name.strip()),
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
            self._watch_task = loop.create_task(self._watch_stream_loop())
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
                    f"磁盘空间不足（剩余 {free_gb:.2f} GB），"
                    f"至少需要 {self._disk_stop_gb:g} GB 才能开始录制"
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
                base_dir=str(self._recordings_root),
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

            mark_row = await sessions_repo.create_session_mark(
                self.conn,
                session_id=self._session_id,
                kind="skip",
                ts_ms=now_ms,
                clip_id=None,
                clock=self.clock,
            )
            mark = MarkModel.model_validate(mark_row)
            self._marks.append(mark)
            self._marks.sort(key=lambda m: (m.ts_ms, m.id))
            self._cursor_ms = now_ms

            await self._write_session_json(self._session_id)
            self._publish_mark_added(mark)
            return ResetCursorResponse(mark=mark, cursor_ms=self._cursor_ms)

    async def list_session_marks(self, session_id: str) -> list[MarkModel]:
        """List timeline marks for ``session_id`` with legacy ``session.json`` fallback."""
        rows = await sessions_repo.list_session_marks(self.conn, session_id)
        if rows:
            return [MarkModel.model_validate(r) for r in rows]

        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            return []
        try:
            session_dir = self._resolve_session_dir(session)
        except PathSecurityError:
            return []
        existing = await asyncio.to_thread(
            _read_existing_session_json, session_dir / "session.json"
        )
        raw_marks = existing.get("marks")
        if not isinstance(raw_marks, list):
            return []
        parsed: list[MarkModel] = []
        for item in raw_marks:
            with contextlib.suppress(Exception):
                parsed.append(MarkModel.model_validate(item))
        parsed.sort(key=lambda m: (m.ts_ms, m.id))
        return parsed

    @staticmethod
    def _find_duplicate_manual_mark(
        rows: Sequence[Mapping[str, Any]],
        target_ts_ms: int,
    ) -> MarkModel | None:
        for row in rows:
            if str(row["kind"]) == "mark" and abs(int(row["ts_ms"]) - target_ts_ms) <= 200:
                return MarkModel.model_validate(row)
        return None

    async def _add_active_mark_unlocked(self, ts_ms: int | None) -> MarkModel:
        assert self._session_id is not None
        target_session_id = self._session_id
        now_ms = self._current_record_ms()
        self._elapsed_ms = max(self._elapsed_ms, now_ms)
        max_ts = max(self._elapsed_ms, now_ms)
        target_ts_ms = now_ms if ts_ms is None else max(0, min(int(ts_ms), max_ts))

        existing_rows = await sessions_repo.list_session_marks(self.conn, target_session_id)
        dup = self._find_duplicate_manual_mark(existing_rows, target_ts_ms)
        if dup is not None:
            return dup

        created = await sessions_repo.create_session_mark(
            self.conn,
            session_id=target_session_id,
            kind="mark",
            ts_ms=target_ts_ms,
            clip_id=None,
            clock=self.clock,
        )
        mark = MarkModel.model_validate(created)
        self._marks.append(mark)
        self._marks.sort(key=lambda m: (m.ts_ms, m.id))
        await self._write_session_json(target_session_id)
        self._publish_mark_added(mark)
        return mark

    async def add_mark(
        self,
        *,
        session_id: str | None = None,
        ts_ms: int | None = None,
    ) -> MarkModel:
        """Add a manual bookmark mark without moving ``cursor_ms`` (deduplicated within 200ms)."""
        if session_id is None:
            async with self._op_lock:
                if self._record_state != "recording" or self._session_id is None:
                    raise RecorderStateError("当前未在录制中，无法打点标记")
                return await self._add_active_mark_unlocked(ts_ms)

        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")

        if self._record_state == "recording" and self._session_id == session_id:
            async with self._op_lock:
                if self._record_state == "recording" and self._session_id == session_id:
                    return await self._add_active_mark_unlocked(ts_ms)
            session = await sessions_repo.get_session(self.conn, session_id)
            if session is None:
                raise ResourceNotFoundError(f"未找到录制场次 {session_id}")

        if ts_ms is None:
            raise ClipTooShortError("已结束场次打点需要指定时间位置")

        max_ts = max(0, int(session["duration_ms"]))
        target_ts_ms = max(0, min(int(ts_ms), max_ts))
        existing_rows = await sessions_repo.list_session_marks(self.conn, session_id)
        dup = self._find_duplicate_manual_mark(existing_rows, target_ts_ms)
        if dup is not None:
            return dup

        created = await sessions_repo.create_session_mark(
            self.conn,
            session_id=session_id,
            kind="mark",
            ts_ms=target_ts_ms,
            clip_id=None,
            clock=self.clock,
        )
        mark = MarkModel.model_validate(created)
        if session_id == self._session_id:
            self._marks.append(mark)
            self._marks.sort(key=lambda m: (m.ts_ms, m.id))
            self._publish_mark_added(mark)
        await self._write_session_json(session_id)
        return mark

    async def delete_mark(self, session_id: str, mark_id: str) -> None:
        """Delete a manual ``mark`` belonging to ``session_id`` (cut/skip marks are protected)."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")
        mark = await sessions_repo.get_session_mark(self.conn, mark_id)
        if mark is None or str(mark["session_id"]) != session_id:
            raise ResourceNotFoundError(f"未找到标记 {mark_id}")
        if str(mark["kind"]) != "mark":
            raise RecorderStateError("仅支持删除手动打点标记")

        await sessions_repo.delete_session_mark(self.conn, session_id, mark_id)
        if session_id == self._session_id:
            self._marks = [m for m in self._marks if m.id != mark_id]
            self._publish_mark_removed(session_id, mark_id)
        await self._write_session_json(session_id, marks_authoritative=True)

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
            raise RecorderStateError("该场次原始录制文件已清理，无法重试切片")

        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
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
        bitrate_bps = (
            self._stream_meta.bitrate_bps
            if (self._stream_meta is not None and self._session_id == clip_model.session_id)
            else 0
        )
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
                bitrate_bps=bitrate_bps,
            )
        )
        return clip_model

    def _pick_unique_clip_stem(
        self,
        clips_dir: Path,
        base_stem: str,
        *,
        exclude_mp4: Path | None = None,
    ) -> str:
        """Pick a non-colliding filename stem (without extension) in ``clips_dir``."""
        candidate = base_stem
        suffix_idx = 2
        while True:
            mp4 = resolve_safe_subpath(clips_dir, f"{candidate}.mp4")
            if exclude_mp4 is not None and mp4 == exclude_mp4:
                return candidate
            if not mp4.exists():
                return candidate
            candidate = f"{base_stem}_{suffix_idx}"
            suffix_idx += 1

    async def recut_clip(
        self,
        clip_id: str,
        *,
        start_ms: int,
        end_ms: int,
        mode: SliceMode | None = None,
        create_new: bool = False,
    ) -> ClipModel:
        """Adjust a clip's ``[start_ms, end_ms]`` (and optional mode) and re-export from raw."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")

        session_id = str(clip["session_id"])
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到所属场次 {session_id}")
        if session["raw_purged"]:
            raise RecorderStateError("该场次原始录制文件已清理，无法调整切片")

        await self.refresh_settings_cache()
        min_clip_ms = int(round(self._min_clip_sec * 1000))
        if end_ms <= start_ms or end_ms - start_ms < min_clip_ms:
            span_sec = (end_ms - start_ms) / 1000.0
            raise ClipTooShortError(
                f"切片时长不能小于 {self._min_clip_sec:g} 秒（当前 {span_sec:.2f} 秒）"
            )

        session_dir = self._resolve_session_dir(session)
        if not session_dir.is_dir():
            raise ResourceNotFoundError(f"场次目录不存在：{session_dir.name}")

        # Flush active master part if recutting within an ongoing recording session
        if self._record_state == "recording" and self._session_id == session_id:
            await self.master_writer.flush()
            if self._active_part_id is not None:
                now_ms = self._current_record_ms()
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

        parts = await self._build_slice_parts(session_id, session_dir)
        # Validate interval overlap up front so caller gets immediate 400 if out of range
        try:
            mapped = map_interval_to_parts(start_ms, end_ms, parts)
        except SliceMappingError as exc:
            raise ClipTooShortError(str(exc)) from exc

        eff_mode: SliceMode = (
            mode if mode is not None else ("smart_cut" if clip["mode"] == "smart_cut" else "copy")
        )
        bitrate_bps = (
            self._stream_meta.bitrate_bps
            if (self._stream_meta is not None and self._session_id == session_id)
            else 0
        )

        clips_dir = session_dir / "clips"
        clips_dir.mkdir(parents=True, exist_ok=True)

        if create_new:
            seq_no = await clips_repo.next_seq_no(self.conn, session_id)
            base_stem = f"{seq_no:03d}_{format_ms_hms(start_ms)}-{format_ms_hms(end_ms)}"
            unique_stem = self._pick_unique_clip_stem(clips_dir, base_stem)
            file_name = f"{unique_stem}.mp4"
            orig_title = str(clip["title"] or "").strip()
            new_title = f"{orig_title} (调整)" if orig_title else ""
            created = await clips_repo.create_clip(
                self.conn,
                session_id=session_id,
                seq_no=seq_no,
                start_ms=start_ms,
                end_ms=end_ms,
                file_name=file_name,
                mode=eff_mode,
                title=new_title,
                has_gap=mapped.has_gap,
                gap_ms=mapped.gap_ms,
                status="queued",
                clock=self.clock,
            )
            clip_model = ClipModel.model_validate(created)
            output_mp4 = resolve_safe_subpath(clips_dir, file_name)
        else:
            updated = await clips_repo.update_clip(
                self.conn,
                clip_id,
                start_ms=start_ms,
                end_ms=end_ms,
                mode=eff_mode,
                has_gap=mapped.has_gap,
                gap_ms=mapped.gap_ms,
                status="queued",
                clear_error=True,
                clock=self.clock,
            )
            assert updated is not None
            clip_model = ClipModel.model_validate(updated)
            output_mp4 = resolve_safe_subpath(clips_dir, str(clip["file_name"]))

        await self._on_clip_updated(clip_model)

        self.slicer.enqueue(
            SliceJob(
                clip_id=clip_model.id,
                session_id=session_id,
                start_ms=start_ms,
                end_ms=end_ms,
                parts=parts,
                output_mp4_path=output_mp4,
                video_codec=str(session["video_codec"]),
                mode=eff_mode,
                bitrate_bps=bitrate_bps,
            )
        )
        return clip_model

    async def resolve_session_directory(self, session_id: str) -> Path:
        """Resolve and validate the on-disk directory for ``session_id``."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")
        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
        if not session_dir.is_dir():
            raise ResourceNotFoundError(f"场次目录不存在：{session_dir.name}")
        return session_dir

    async def resolve_clip_file(
        self,
        clip_id: str,
        *,
        kind: Literal["media", "thumb"] = "media",
    ) -> tuple[dict[str, Any], Path]:
        """Resolve and validate a clip's ``.mp4`` or ``.jpg`` path inside its session root."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")
        session = await sessions_repo.get_session(self.conn, str(clip["session_id"]))
        if session is None:
            raise ResourceNotFoundError(f"未找到所属场次 {clip['session_id']}")
        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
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
        """Update clip title and optionally rename ``.mp4`` / ``.jpg`` safely."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")
        session = await sessions_repo.get_session(self.conn, str(clip["session_id"]))
        if session is None:
            raise ResourceNotFoundError(f"未找到所属场次 {clip['session_id']}")

        cleaned_title = title.strip()
        new_file_name: str | None = None
        new_thumb_name: str | None = None
        new_sub_srt: str | None = None
        new_sub_txt: str | None = None
        new_sub_json: str | None = None

        if rename_file and cleaned_title and clip["status"] == "ready":
            await self.refresh_settings_cache()
            session_dir = self._resolve_session_dir(session)
            clips_dir = session_dir / "clips"
            safe_stem = sanitize_filename_component(cleaned_title, fallback="clip", max_len=64)
            base_stem = f"{int(clip['seq_no']):03d}_{safe_stem}"
            old_mp4 = resolve_safe_subpath(clips_dir, str(clip["file_name"]))
            unique_stem = self._pick_unique_clip_stem(clips_dir, base_stem, exclude_mp4=old_mp4)
            candidate_mp4_name = f"{unique_stem}.mp4"
            new_mp4 = resolve_safe_subpath(clips_dir, candidate_mp4_name)
            if old_mp4 != new_mp4 and old_mp4.is_file():
                os.replace(old_mp4, new_mp4)
                new_file_name = candidate_mp4_name
                if clip["thumb_name"]:
                    old_thumb = resolve_safe_subpath(clips_dir, str(clip["thumb_name"]))
                    candidate_thumb_name = f"{unique_stem}.jpg"
                    new_thumb = resolve_safe_subpath(clips_dir, candidate_thumb_name)
                    if old_thumb.is_file() and old_thumb != new_thumb:
                        os.replace(old_thumb, new_thumb)
                        new_thumb_name = candidate_thumb_name
                for old_key, ext in (
                    ("subtitle_srt_name", ".srt"),
                    ("subtitle_txt_name", ".txt"),
                    ("subtitle_json_name", ".transcript.json"),
                ):
                    old_sub_name = clip.get(old_key)
                    if old_sub_name:
                        old_sub = resolve_safe_subpath(clips_dir, str(old_sub_name))
                        candidate_sub_name = f"{unique_stem}{ext}"
                        new_sub = resolve_safe_subpath(clips_dir, candidate_sub_name)
                        if old_sub.is_file() and old_sub != new_sub:
                            os.replace(old_sub, new_sub)
                            if old_key == "subtitle_srt_name":
                                new_sub_srt = candidate_sub_name
                            elif old_key == "subtitle_txt_name":
                                new_sub_txt = candidate_sub_name
                            else:
                                new_sub_json = candidate_sub_name

        updated = await clips_repo.update_clip(
            self.conn,
            clip_id,
            title=cleaned_title,
            file_name=new_file_name,
            thumb_name=new_thumb_name,
            subtitle_srt_name=new_sub_srt,
            subtitle_txt_name=new_sub_txt,
            subtitle_json_name=new_sub_json,
            clock=self.clock,
        )
        assert updated is not None
        clip_model = ClipModel.model_validate(updated)
        await self._on_clip_updated(clip_model)
        return clip_model

    async def delete_clip(self, clip_id: str) -> None:
        """Remove a clip's ``.mp4``, ``.jpg``, subtitle files, and its DB row."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")
        session_id = str(clip["session_id"])
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is not None:
            await self.refresh_settings_cache()
            try:
                session_dir = self._resolve_session_dir(session)
                clips_dir = session_dir / "clips"
                mp4_path = resolve_safe_subpath(clips_dir, str(clip["file_name"]))
                with contextlib.suppress(OSError):
                    mp4_path.unlink()
                if clip["thumb_name"]:
                    thumb_path = resolve_safe_subpath(clips_dir, str(clip["thumb_name"]))
                    with contextlib.suppress(OSError):
                        thumb_path.unlink()
                for sub_key in ("subtitle_srt_name", "subtitle_txt_name", "subtitle_json_name"):
                    sub_name = clip.get(sub_key)
                    if sub_name:
                        sub_path = resolve_safe_subpath(clips_dir, str(sub_name))
                        with contextlib.suppress(OSError):
                            sub_path.unlink()
            except PathSecurityError:
                log.warning("Skipped file deletion due to unsafe path for clip %s", clip_id)

        await clips_repo.delete_clip(self.conn, clip_id)
        if session_id == self._session_id:
            self._clips = [c for c in self._clips if c.id != clip_id]
        await self._write_session_json(session_id)

    def _ensure_asr_model_ready(self) -> None:
        if self.subtitle_worker.has_custom_transcriber:
            return
        model_dir = self._asr_models_dir / self._asr_model_name
        if not is_valid_qwen_model_dir(model_dir):
            raise RecorderStateError("自动字幕组件尚未下载，可在「设置 → 自动字幕」一键下载")

    async def transcribe_clip(self, clip_id: str) -> ClipModel:
        """Queue offline ASR subtitle transcription for a ready clip."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")
        if clip["status"] != "ready":
            raise RecorderStateError("切片尚未导出就绪，无法识别字幕")

        session_id = str(clip["session_id"])
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到所属场次 {session_id}")

        if clip["subtitle_status"] in ("queued", "running") and self.subtitle_worker.is_busy(
            "clip", clip_id
        ):
            return ClipModel.model_validate(clip)

        await self.refresh_settings_cache()
        self._ensure_asr_model_ready()
        session_dir = self._resolve_session_dir(session)
        clips_dir = session_dir / "clips"
        mp4_path = resolve_safe_subpath(clips_dir, str(clip["file_name"]))
        if not mp4_path.is_file() or mp4_path.stat().st_size <= 0:
            raise ResourceNotFoundError(f"切片文件不存在：{mp4_path.name}")

        updated = await clips_repo.update_clip(
            self.conn,
            clip_id,
            subtitle_status="queued",
            clear_subtitle_error=True,
            clock=self.clock,
        )
        assert updated is not None
        clip_model = ClipModel.model_validate(updated)
        await self._on_clip_updated(clip_model)
        self._publish_subtitle_updated(
            target_kind="clip",
            target_id=clip_model.id,
            session_id=clip_model.session_id,
            subtitle_status=clip_model.subtitle_status,
            subtitle_srt_name=clip_model.subtitle_srt_name,
            subtitle_txt_name=clip_model.subtitle_txt_name,
            subtitle_json_name=clip_model.subtitle_json_name,
            subtitle_error=clip_model.subtitle_error,
        )

        self.subtitle_worker.enqueue(
            SubtitleJob(
                target_kind="clip",
                target_id=clip_model.id,
                session_id=session_id,
                media_paths=(mp4_path,),
                output_dir=clips_dir,
                output_stem=mp4_path.stem,
                models_dir=self._asr_models_dir,
                model_name=self._asr_model_name,
                hotwords=self._asr_hotwords,
            )
        )
        return clip_model

    async def transcribe_session_master(self, session_id: str) -> SessionSummaryModel:
        """Queue offline ASR subtitle transcription for a completed session's master video/raw."""
        if self._record_state == "recording" and self._session_id == session_id:
            raise RecorderStateError("当前场次正在录制中，请先停止录制后再识别整场字幕")

        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")

        if session["master_subtitle_status"] in (
            "queued",
            "running",
        ) and self.subtitle_worker.is_busy("session", session_id):
            return SessionSummaryModel.model_validate(session)

        await self.refresh_settings_cache()
        self._ensure_asr_model_ready()
        session_dir = self._resolve_session_dir(session)
        if not session_dir.is_dir():
            raise ResourceNotFoundError(f"场次目录不存在：{session_dir.name}")

        media_paths: tuple[Path, ...] = ()
        output_stem = "master_subtitles"

        master_mp4_name = session.get("master_mp4_name")
        if session.get("master_export_status") == "ready" and master_mp4_name:
            candidate_mp4 = resolve_safe_subpath(session_dir, str(master_mp4_name))
            if candidate_mp4.is_file() and candidate_mp4.stat().st_size > 0:
                media_paths = (candidate_mp4,)
                output_stem = candidate_mp4.stem

        if not media_paths:
            if session["raw_purged"]:
                raise RecorderStateError(
                    "该场次尚未导出整场录像，且原始录制文件已清理，无法识别整场字幕"
                )
            parts = await self._build_slice_parts(session_id, session_dir)
            valid_parts = tuple(
                p.file_path
                for p in parts
                if p.file_path.is_file() and p.file_path.stat().st_size > 0
            )
            if not valid_parts:
                raise RecorderStateError("未找到可用于字幕识别的整场录像或原始录制文件")
            media_paths = valid_parts
            output_stem = "master_subtitles"

        updated = await sessions_repo.update_session(
            self.conn,
            session_id,
            master_subtitle_status="queued",
            clear_master_subtitle_error=True,
            clock=self.clock,
        )
        assert updated is not None
        session_model = SessionSummaryModel.model_validate(updated)
        await self._write_session_json(session_id)
        self._publish_subtitle_updated(
            target_kind="session",
            target_id=session_model.id,
            session_id=session_model.id,
            subtitle_status=session_model.master_subtitle_status,
            subtitle_srt_name=session_model.master_subtitle_srt_name,
            subtitle_txt_name=session_model.master_subtitle_txt_name,
            subtitle_json_name=session_model.master_subtitle_json_name,
            subtitle_error=session_model.master_subtitle_error,
        )

        self.subtitle_worker.enqueue(
            SubtitleJob(
                target_kind="session",
                target_id=session_id,
                session_id=session_id,
                media_paths=media_paths,
                output_dir=session_dir,
                output_stem=output_stem,
                models_dir=self._asr_models_dir,
                model_name=self._asr_model_name,
                hotwords=self._asr_hotwords,
            )
        )
        return session_model

    def _load_subtitle_detail_from_disk(
        self,
        *,
        target_kind: SubtitleTargetKind,
        target_id: str,
        session_id: str,
        base_dir: Path,
        subtitle_status: SubtitleStatus,
        srt_name: str | None,
        txt_name: str | None,
        json_name: str | None,
        subtitle_error: str | None,
    ) -> SubtitleDetailModel:
        detail = SubtitleDetailModel(
            target_kind=target_kind,
            target_id=target_id,
            session_id=session_id,
            subtitle_status=subtitle_status,
            subtitle_srt_name=srt_name,
            subtitle_txt_name=txt_name,
            subtitle_json_name=json_name,
            subtitle_error=subtitle_error,
        )
        if not json_name:
            return detail
        json_path = resolve_safe_subpath(base_dir, json_name)
        if not json_path.is_file():
            return detail
        try:
            transcript = read_transcript_json(json_path)
        except (OSError, ValueError, SubtitleAsrError) as exc:
            log.warning("Failed reading subtitle transcript %s: %s", json_path, exc)
            return detail
        return detail.model_copy(
            update={
                "version": transcript.version,
                "model": transcript.model,
                "language": transcript.language,
                "hotwords": list(transcript.hotwords),
                "duration_ms": transcript.duration_ms,
                "segments": [
                    SubtitleSegmentModel(
                        index=cue.index,
                        start_ms=cue.start_ms,
                        end_ms=cue.end_ms,
                        text=cue.text,
                    )
                    for cue in transcript.segments
                ],
            }
        )

    async def get_clip_subtitles(self, clip_id: str) -> SubtitleDetailModel:
        """Read structured subtitle metadata and cues for ``clip_id``."""
        clip = await clips_repo.get_clip(self.conn, clip_id)
        if clip is None:
            raise ResourceNotFoundError(f"未找到切片 {clip_id}")
        session_id = str(clip["session_id"])
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到所属场次 {session_id}")
        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
        clip_model = ClipModel.model_validate(clip)
        return self._load_subtitle_detail_from_disk(
            target_kind="clip",
            target_id=clip_model.id,
            session_id=session_id,
            base_dir=session_dir / "clips",
            subtitle_status=clip_model.subtitle_status,
            srt_name=clip_model.subtitle_srt_name,
            txt_name=clip_model.subtitle_txt_name,
            json_name=clip_model.subtitle_json_name,
            subtitle_error=clip_model.subtitle_error,
        )

    async def get_session_subtitles(self, session_id: str) -> SubtitleDetailModel:
        """Read structured subtitle metadata and cues for ``session_id`` master."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")
        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
        session_model = SessionSummaryModel.model_validate(session)
        return self._load_subtitle_detail_from_disk(
            target_kind="session",
            target_id=session_model.id,
            session_id=session_model.id,
            base_dir=session_dir,
            subtitle_status=session_model.master_subtitle_status,
            srt_name=session_model.master_subtitle_srt_name,
            txt_name=session_model.master_subtitle_txt_name,
            json_name=session_model.master_subtitle_json_name,
            subtitle_error=session_model.master_subtitle_error,
        )

    async def resolve_subtitle_download(
        self,
        target_kind: SubtitleTargetKind,
        target_id: str,
        fmt: SubtitleFormat,
    ) -> tuple[str, Path, str]:
        """Resolve and strictly validate a ``.srt`` / ``.txt`` / ``.transcript.json`` path."""
        media_types: dict[SubtitleFormat, str] = {
            "srt": "application/x-subrip; charset=utf-8",
            "txt": "text/plain; charset=utf-8",
            "json": "application/json; charset=utf-8",
        }
        if target_kind == "clip":
            clip = await clips_repo.get_clip(self.conn, target_id)
            if clip is None:
                raise ResourceNotFoundError(f"未找到切片 {target_id}")
            session = await sessions_repo.get_session(self.conn, str(clip["session_id"]))
            if session is None:
                raise ResourceNotFoundError(f"未找到所属场次 {clip['session_id']}")
            await self.refresh_settings_cache()
            base_dir = self._resolve_session_dir(session) / "clips"
            name_map: dict[SubtitleFormat, str | None] = {
                "srt": clip.get("subtitle_srt_name"),
                "txt": clip.get("subtitle_txt_name"),
                "json": clip.get("subtitle_json_name"),
            }
            file_name = name_map[fmt]
        else:
            session = await sessions_repo.get_session(self.conn, target_id)
            if session is None:
                raise ResourceNotFoundError(f"未找到录制场次 {target_id}")
            await self.refresh_settings_cache()
            base_dir = self._resolve_session_dir(session)
            session_name_map: dict[SubtitleFormat, str | None] = {
                "srt": session.get("master_subtitle_srt_name"),
                "txt": session.get("master_subtitle_txt_name"),
                "json": session.get("master_subtitle_json_name"),
            }
            file_name = session_name_map[fmt]

        if not file_name:
            raise ResourceNotFoundError("字幕文件尚未生成")
        target = resolve_safe_subpath(base_dir, str(file_name))
        if not target.is_file():
            raise ResourceNotFoundError(f"字幕文件不存在：{target.name}")
        return str(file_name), target, media_types[fmt]

    async def purge_session_raw(self, session_id: str) -> PurgeRawResponse:
        """Delete ``raw/*.flv`` files for ``session_id`` while keeping clips and master MP4."""
        if self._record_state == "recording" and self._session_id == session_id:
            raise RecorderStateError("当前场次正在录制中，无法清理原始录制文件")
        export_task = self._master_export_tasks.get(session_id)
        if session_id in self._master_exporting_sessions or (
            export_task is not None and not export_task.done()
        ):
            raise RecorderStateError("当前场次正在导出整场录像，请稍后再清理原始录制文件")
        if self.subtitle_worker.is_busy("session", session_id):
            raise RecorderStateError("当前场次正在识别整场字幕，请稍后再清理原始录制文件")

        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")

        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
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

        preview_cache_dir = session_dir / PREVIEW_CACHE_DIR_NAME
        async with self._get_preview_mp4_lock(session_id), self._get_filmstrip_lock(session_id):
            if preview_cache_dir.is_dir():
                for cache_item in preview_cache_dir.rglob("*"):
                    if cache_item.is_file():
                        with contextlib.suppress(OSError):
                            freed_bytes += cache_item.stat().st_size
                await asyncio.to_thread(shutil.rmtree, preview_cache_dir, True)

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

    async def export_session_master(self, session_id: str) -> SessionSummaryModel:
        """Start background lossless remux/concat of ``raw/part_*.flv`` into ``master_*.mp4``."""
        if self._record_state == "recording" and self._session_id == session_id:
            raise RecorderStateError("当前场次正在录制中，请先停止录制后再导出整场录像")

        # Atomically check-and-reserve the in-flight slot BEFORE the first ``await``
        # so double-clicking export cannot race and spawn two concurrent FFmpeg jobs.
        existing_task = self._master_export_tasks.get(session_id)
        if session_id in self._master_exporting_sessions or (
            existing_task is not None and not existing_task.done()
        ):
            existing = await sessions_repo.get_session(self.conn, session_id)
            if existing is None:
                raise ResourceNotFoundError(f"未找到录制场次 {session_id}")
            return SessionSummaryModel.model_validate(existing)

        self._master_exporting_sessions.add(session_id)
        task_started = False
        try:
            session = await sessions_repo.get_session(self.conn, session_id)
            if session is None:
                raise ResourceNotFoundError(f"未找到录制场次 {session_id}")
            if session["raw_purged"]:
                raise RecorderStateError("该场次原始录制文件已清理，无法导出整场录像")

            await self.refresh_settings_cache()
            session_dir = self._resolve_session_dir(session)
            if not session_dir.is_dir():
                raise ResourceNotFoundError(f"场次目录不存在：{session_dir.name}")

            parts = await self._build_slice_parts(session_id, session_dir)
            valid_parts = tuple(
                p for p in parts if p.file_path.is_file() and p.file_path.stat().st_size > 0
            )
            if not valid_parts:
                raise RecorderStateError("未找到可用的原始录制文件")

            safe_title = sanitize_filename_component(
                str(session["room_title"]),
                fallback=str(session["room_id"] or "session"),
                max_len=40,
            )
            mp4_name = f"master_{safe_title}.mp4"
            output_mp4 = resolve_safe_subpath(session_dir, mp4_name)
            video_codec = str(session["video_codec"])

            updated = await sessions_repo.update_session(
                self.conn,
                session_id,
                master_mp4_name=mp4_name,
                master_export_status="exporting",
                clear_master_export_error=True,
                clock=self.clock,
            )
            assert updated is not None
            await self._write_session_json(session_id)
            self._publish_session_master_updated(
                session_id=session_id,
                status="exporting",
                mp4_name=mp4_name,
                error=None,
            )

            async def _run_export() -> None:
                try:
                    await export_master_mp4(
                        parts=valid_parts,
                        output_mp4_path=output_mp4,
                        video_codec=video_codec,
                        temp_tag=session_id,
                    )
                except asyncio.CancelledError:
                    log.info("Master export for session %s cancelled", session_id)
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning("Master export failed for session %s: %s", session_id, exc)
                    await sessions_repo.update_session(
                        self.conn,
                        session_id,
                        master_export_status="failed",
                        master_export_error=str(exc),
                        clock=self.clock,
                    )
                    await self._write_session_json(session_id)
                    self._publish_session_master_updated(
                        session_id=session_id,
                        status="failed",
                        mp4_name=mp4_name,
                        error=str(exc),
                    )
                    return

                await sessions_repo.update_session(
                    self.conn,
                    session_id,
                    master_mp4_name=mp4_name,
                    master_export_status="ready",
                    clear_master_export_error=True,
                    clock=self.clock,
                )
                await self._write_session_json(session_id)
                self._publish_session_master_updated(
                    session_id=session_id,
                    status="ready",
                    mp4_name=mp4_name,
                    error=None,
                )

            task = asyncio.get_running_loop().create_task(
                _run_export(), name=f"master-export-{session_id}"
            )
            self._master_export_tasks[session_id] = task
            task_started = True

            def _cleanup_master_task(_t: asyncio.Task[None]) -> None:
                self._master_export_tasks.pop(session_id, None)
                self._master_exporting_sessions.discard(session_id)

            task.add_done_callback(_cleanup_master_task)
            return SessionSummaryModel.model_validate(updated)
        finally:
            if not task_started:
                self._master_exporting_sessions.discard(session_id)

    async def resolve_session_master_file(self, session_id: str) -> tuple[dict[str, Any], Path]:
        """Resolve and validate the exported ``master_*.mp4`` file for ``session_id``."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")
        mp4_name = session.get("master_mp4_name")
        if not mp4_name or session.get("master_export_status") != "ready":
            raise ResourceNotFoundError("整场录像尚未导出就绪")
        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
        target = resolve_safe_subpath(session_dir, str(mp4_name))
        if not target.is_file():
            raise ResourceNotFoundError(f"整场录像文件不存在：{target.name}")
        return session, target

    async def _flush_active_part_if_recording(self, session_id: str) -> int | None:
        """Flush ``master_writer`` and sync active raw part stats if ``session_id`` is live."""
        if self._record_state != "recording" or self._session_id != session_id:
            return None
        await self.master_writer.flush()
        now_ms = self._current_record_ms()
        self._elapsed_ms = max(self._elapsed_ms, now_ms)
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
        return now_ms

    def _find_ready_master_mp4(self, session: Mapping[str, Any], session_dir: Path) -> Path | None:
        mp4_name = session.get("master_mp4_name")
        if session.get("master_export_status") != "ready" or not mp4_name:
            return None
        try:
            candidate = resolve_safe_subpath(session_dir, str(mp4_name))
        except PathSecurityError:
            return None
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            return None
        return None

    async def _resolve_preview_parts(
        self,
        session: Mapping[str, Any],
        session_dir: Path,
        *,
        duration_ms: int,
    ) -> tuple[RawPartSliceInput, ...]:
        session_id = str(session["id"])
        if session["raw_purged"]:
            master_mp4 = self._find_ready_master_mp4(session, session_dir)
            if master_mp4 is not None:
                return (
                    RawPartSliceInput(
                        part_index=1,
                        file_path=master_mp4,
                        logical_start_ms=0,
                        logical_end_ms=max(0, int(duration_ms)),
                        keyframes_ms=(),
                    ),
                )
            return ()

        parts = await self._build_slice_parts(session_id, session_dir)
        valid_parts = tuple(
            p for p in parts if p.file_path.is_file() and p.file_path.stat().st_size > 0
        )
        if valid_parts:
            return valid_parts

        master_mp4 = self._find_ready_master_mp4(session, session_dir)
        if master_mp4 is not None:
            return (
                RawPartSliceInput(
                    part_index=1,
                    file_path=master_mp4,
                    logical_start_ms=0,
                    logical_end_ms=max(0, int(duration_ms)),
                    keyframes_ms=(),
                ),
            )
        return ()

    async def prepare_session_preview(self, session_id: str) -> SessionPreviewInfoModel:
        """Prepare whole-track MP4 preview (or report live/unavailable status) for a session."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")

        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
        is_recording = self._record_state == "recording" and self._session_id == session_id
        live_now = await self._flush_active_part_if_recording(session_id) if is_recording else None
        duration_ms = max(0, int(session["duration_ms"]), live_now or 0)
        orientation: Orientation = (
            "portrait" if str(session["orientation"]) == "portrait" else "landscape"
        )
        width = int(session["width"])
        height = int(session["height"])
        raw_purged = bool(session["raw_purged"])

        if is_recording:
            return SessionPreviewInfoModel(
                session_id=session_id,
                duration_ms=duration_ms,
                orientation=orientation,
                width=width,
                height=height,
                is_recording=True,
                raw_purged=raw_purged,
                has_preview_video=False,
                preview_video_url=None,
                preview_status="recording_live",
            )

        master_mp4 = self._find_ready_master_mp4(session, session_dir)
        if master_mp4 is not None:
            mtime = int(master_mp4.stat().st_mtime_ns)
            return SessionPreviewInfoModel(
                session_id=session_id,
                duration_ms=duration_ms,
                orientation=orientation,
                width=width,
                height=height,
                is_recording=False,
                raw_purged=raw_purged,
                has_preview_video=True,
                preview_video_url=f"/api/sessions/{session_id}/preview/media?v={mtime}",
                preview_status="ready",
            )

        if raw_purged or not session_dir.is_dir():
            return SessionPreviewInfoModel(
                session_id=session_id,
                duration_ms=duration_ms,
                orientation=orientation,
                width=width,
                height=height,
                is_recording=False,
                raw_purged=raw_purged,
                has_preview_video=False,
                preview_video_url=None,
                preview_status="unavailable",
            )

        parts = await self._build_slice_parts(session_id, session_dir)
        valid_parts = tuple(
            p for p in parts if p.file_path.is_file() and p.file_path.stat().st_size > 0
        )
        if not valid_parts:
            return SessionPreviewInfoModel(
                session_id=session_id,
                duration_ms=duration_ms,
                orientation=orientation,
                width=width,
                height=height,
                is_recording=False,
                raw_purged=raw_purged,
                has_preview_video=False,
                preview_video_url=None,
                preview_status="unavailable",
            )

        async with self._get_preview_mp4_lock(session_id):
            preview_mp4 = await ensure_preview_mp4(
                session_dir=session_dir,
                parts=valid_parts,
                video_codec=str(session["video_codec"]),
                temp_tag=session_id,
            )
            mtime = int(preview_mp4.stat().st_mtime_ns)

        return SessionPreviewInfoModel(
            session_id=session_id,
            duration_ms=duration_ms,
            orientation=orientation,
            width=width,
            height=height,
            is_recording=False,
            raw_purged=raw_purged,
            has_preview_video=True,
            preview_video_url=f"/api/sessions/{session_id}/preview/media?v={mtime}",
            preview_status="ready",
        )

    async def resolve_session_preview_media(self, session_id: str) -> Path:
        """Resolve whole-track preview MP4 path (master MP4 or cached ``preview_master.mp4``)."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")

        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)

        master_mp4 = self._find_ready_master_mp4(session, session_dir)
        if master_mp4 is not None:
            return master_mp4

        if self._record_state == "recording" and self._session_id == session_id:
            raise ResourceNotFoundError("录制进行中暂不提供整场预览视频")
        if session["raw_purged"]:
            raise ResourceNotFoundError("该场次原始录制文件已清理，无法加载预览视频")
        if not session_dir.is_dir():
            raise ResourceNotFoundError(f"场次目录不存在：{session_dir.name}")

        parts = await self._build_slice_parts(session_id, session_dir)
        valid_parts = tuple(
            p for p in parts if p.file_path.is_file() and p.file_path.stat().st_size > 0
        )
        if not valid_parts:
            raise ResourceNotFoundError("未找到可用的原始录制文件")

        async with self._get_preview_mp4_lock(session_id):
            return await ensure_preview_mp4(
                session_dir=session_dir,
                parts=valid_parts,
                video_codec=str(session["video_codec"]),
                temp_tag=session_id,
            )

    async def get_session_filmstrip(
        self,
        session_id: str,
        *,
        count: int = 16,
    ) -> SessionFilmstripResponseModel:
        """Return cached or freshly extracted filmstrip thumbnail descriptors for ``session_id``."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")

        clamped_count = max(4, min(32, int(count)))
        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
        live_now = await self._flush_active_part_if_recording(session_id)
        duration_ms = max(0, int(session["duration_ms"]), live_now or 0)

        parts = await self._resolve_preview_parts(session, session_dir, duration_ms=duration_ms)
        if not parts:
            return SessionFilmstripResponseModel(
                session_id=session_id,
                duration_ms=duration_ms,
                count=0,
                thumbs=[],
            )

        async with self._get_filmstrip_lock(session_id):
            entries = await generate_filmstrip(
                session_dir=session_dir,
                parts=parts,
                duration_ms=duration_ms,
                count=clamped_count,
            )
            filmstrip_dir = session_dir / PREVIEW_CACHE_DIR_NAME / FILMSTRIP_DIR_NAME
            thumbs: list[FilmstripThumbModel] = []
            for idx, ts_ms, fname in entries:
                thumb_file = filmstrip_dir / fname
                try:
                    mtime = int(thumb_file.stat().st_mtime_ns) if thumb_file.is_file() else 0
                except OSError:
                    mtime = 0
                thumbs.append(
                    FilmstripThumbModel(
                        index=idx,
                        ts_ms=ts_ms,
                        url=f"/api/sessions/{session_id}/preview/thumbs/{fname}?v={mtime}",
                    )
                )

        return SessionFilmstripResponseModel(
            session_id=session_id,
            duration_ms=duration_ms,
            count=len(thumbs),
            thumbs=thumbs,
        )

    async def resolve_session_preview_thumb(self, session_id: str, file_name: str) -> Path:
        """Strictly resolve a filmstrip JPEG file inside ``.preview_cache/filmstrip``."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")
        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
        filmstrip_dir = session_dir / PREVIEW_CACHE_DIR_NAME / FILMSTRIP_DIR_NAME
        target = resolve_safe_subpath(filmstrip_dir, file_name)
        if target.suffix.lower() not in (".jpg", ".jpeg") or not target.is_file():
            raise ResourceNotFoundError(f"缩略图文件不存在：{file_name}")
        return target

    async def extract_session_preview_frame(self, session_id: str, *, ts_ms: int) -> bytes:
        """Extract a live or historical JPEG preview frame at logical ``ts_ms``."""
        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")
        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
        live_now = await self._flush_active_part_if_recording(session_id)
        duration_ms = max(0, int(session["duration_ms"]), live_now or 0)
        parts = await self._resolve_preview_parts(session, session_dir, duration_ms=duration_ms)
        if not parts:
            raise ResourceNotFoundError("未找到可用的视频文件，无法提取预览帧")
        return await extract_frame_jpeg(parts=parts, ts_ms=ts_ms)

    async def delete_session(self, session_id: str) -> None:
        """Delete a completed session's DB rows (cascade) and its entire on-disk directory."""
        if self._record_state == "recording" and self._session_id == session_id:
            raise RecorderStateError("当前场次正在录制中，无法删除")
        export_task = self._master_export_tasks.get(session_id)
        if session_id in self._master_exporting_sessions or (
            export_task is not None and not export_task.done()
        ):
            raise RecorderStateError("当前场次正在导出整场录像，请稍后再删除")
        if self.subtitle_worker.is_busy("session", session_id):
            raise RecorderStateError("当前场次正在识别整场字幕，请稍后再删除")

        session = await sessions_repo.get_session(self.conn, session_id)
        if session is None:
            raise ResourceNotFoundError(f"未找到录制场次 {session_id}")

        await self.refresh_settings_cache()
        session_dir = self._resolve_session_dir(session)
        if session_dir.exists():
            await asyncio.to_thread(shutil.rmtree, session_dir, True)

        await sessions_repo.delete_session(self.conn, session_id)
        self._preview_mp4_locks.pop(session_id, None)
        self._filmstrip_locks.pop(session_id, None)
        if self._session_id == session_id:
            self._session_id = None
            self._session_dir = None
            self._session_dir_rel = None
            self._marks.clear()
            self._gaps.clear()
            self._clips.clear()

    async def purge_expired_raw_sessions(self) -> list[str]:
        """Auto-purge ``raw/*.flv`` for completed sessions older than ``raw_retention_days``."""
        await self.refresh_settings_cache()
        days = self._raw_retention_days
        if days <= 0:
            return []

        cutoff = self.clock.now() - timedelta(days=days)
        cutoff_iso = format_utc_iso(cutoff)
        candidates = await sessions_repo.list_expired_raw_sessions(
            self.conn, cutoff_iso=cutoff_iso
        )
        purged_ids: list[str] = []
        for session in candidates:
            sid = str(session["id"])
            if self._record_state == "recording" and self._session_id == sid:
                continue
            try:
                res = await self.purge_session_raw(sid)
                purged_ids.append(sid)
                log.info(
                    "Auto-purged expired raw files for session %s (retention=%dd, "
                    "removed=%d, freed=%d bytes)",
                    sid,
                    days,
                    res.removed_files,
                    res.freed_bytes,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("Failed auto-purging expired raw session %s: %s", sid, exc)
        return purged_ids

    async def disconnect(self) -> SessionSnapshotModel:
        """Auto-stop active recording (saving tail), stop ingest pipe, and return idle snapshot."""
        async with self._op_lock:
            if self._record_state == "recording":
                await self._stop_record_unlocked(export_tail=None, ended=False)
            await self._disconnect_unlocked(reset_error=True)
            self._publish_session_state()
            return self.snapshot()

    async def simulate_drop(self, duration_sec: float = 5.0) -> None:
        """Sim-mode helper: drop the active FLV pipe (even while recording) and auto-rollover."""
        if not self.config.is_sim:
            raise RuntimeError("simulate_drop is only supported in sim mode")
        async with self._op_lock:
            if self._connection_state != "previewing" or self._source is None:
                raise RuntimeError("当前未处于预览连接状态，无法模拟断流")
            self._sim_drop_active = True
            source = self._source
            await self._stop_pipe_and_pump()
            self.stream_hub.reset()
            gap_start_ms, gap_start_mono = await self._finalize_active_part_for_drop_unlocked()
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
                        await self._open_reconnected_part_unlocked(
                            gap_start_ms=gap_start_ms,
                            gap_start_mono=gap_start_mono,
                        )
                        self._connection_state = "previewing"
                        self._sim_drop_active = False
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
                finally:
                    self._sim_drop_active = False

            self._drop_task = asyncio.get_running_loop().create_task(_recover())

    async def shutdown(self) -> None:
        """Disconnect active room (saving active recording) and drain background tasks."""
        await self.disconnect()
        if self._master_export_tasks:
            tasks = tuple(self._master_export_tasks.values())
            for t in tasks:
                if not t.done():
                    t.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(*tasks, return_exceptions=True)
            self._master_export_tasks.clear()
        self._master_exporting_sessions.clear()
        await self.slicer.shutdown(wait_timeout_sec=10.0)
        await self.subtitle_worker.shutdown(wait_timeout_sec=5.0)
        await self.model_downloader.shutdown()
        await self.browser_installer.shutdown()
