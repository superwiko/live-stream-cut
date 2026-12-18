"""REST and WebSocket shared Pydantic v2 models (SPEC 5.1 & 5.2)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

RunMode = Literal["real", "sim"]
Orientation = Literal["portrait", "landscape"]
ProtocolKind = Literal["flv", "hls"]
SliceMode = Literal["copy", "smart_cut"]
ConnectionState = Literal["idle", "connecting", "previewing", "reconnecting", "ended"]
RecordState = Literal["stopped", "recording"]
SessionStatus = Literal["recording", "stopped", "ended", "crash_recovered"]
ClipStatus = Literal["queued", "exporting", "ready", "failed"]
MasterExportStatus = Literal["idle", "exporting", "ready", "failed"]
SubtitleStatus = Literal["idle", "queued", "running", "ready", "failed"]
SubtitleTargetKind = Literal["clip", "session"]
SubtitleFormat = Literal["srt", "txt", "json"]
ModelDownloadState = Literal["idle", "downloading", "ready", "failed", "cancelled"]
BrowserKind = Literal["chrome", "msedge", "chromium"]
BrowserInstallState = Literal["idle", "installing", "ready", "failed", "cancelled"]
UpdateInstallState = Literal[
    "idle",
    "downloading",
    "verifying",
    "ready_to_restart",
    "installing",
    "restarting",
    "failed",
    "cancelled",
]
UpdateKind = Literal["patch", "dmg"]
AsrProvider = Literal["local_qwen", "cloud_api"]
MarkKind = Literal["cut", "skip", "mark"]
PreviewStatus = Literal["ready", "recording_live", "unavailable"]
UiLanguage = Literal["auto", "zh-CN", "en-US"]


class StreamMetaModel(BaseModel):
    """Public stream metadata sent over REST and /ws/console (excludes request headers)."""

    stream_url: str
    protocol: ProtocolKind
    quality_label: str = ""
    coded_width: int
    coded_height: int
    rotation: int = 0
    display_width: int
    display_height: int
    orientation: Orientation
    fps: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""
    bitrate_bps: int = 0


class SavedRoomModel(BaseModel):
    room_id: str
    platform: str = "douyin"
    room_ref: str
    name: str = ""
    archived: bool = False
    last_used_at: str
    created_at: str
    updated_at: str


class RoomUpdateRequest(BaseModel):
    name: str = Field(min_length=0, max_length=120)


class MarkModel(BaseModel):
    id: str
    kind: MarkKind
    ts_ms: int
    clip_id: str | None = None


class GapModel(BaseModel):
    start_ms: int
    end_ms: int
    duration_ms: int


class RawPartModel(BaseModel):
    id: str
    session_id: str
    part_index: int
    file_name: str
    logical_start_ms: int
    logical_end_ms: int
    duration_ms: int
    gap_before_ms: int
    size_bytes: int
    keyframes_ms: list[int] = Field(default_factory=list)
    created_at: str


class ClipModel(BaseModel):
    id: str
    session_id: str
    seq_no: int
    title: str = ""
    start_ms: int
    end_ms: int
    duration_ms: int
    actual_start_ms: int | None = None
    actual_end_ms: int | None = None
    mode: SliceMode = "copy"
    has_gap: bool = False
    gap_ms: int = 0
    file_name: str
    thumb_name: str | None = None
    size_bytes: int = 0
    status: ClipStatus = "queued"
    error: str | None = None
    subtitle_status: SubtitleStatus = "idle"
    subtitle_srt_name: str | None = None
    subtitle_txt_name: str | None = None
    subtitle_json_name: str | None = None
    subtitle_error: str | None = None
    created_at: str
    updated_at: str


class SessionSummaryModel(BaseModel):
    id: str
    platform: str = "douyin"
    room_id: str
    room_ref: str
    room_title: str = ""
    dir_rel_path: str
    base_dir: str = ""
    orientation: Orientation
    width: int
    height: int
    coded_width: int
    coded_height: int
    rotation: int = 0
    fps: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""
    quality_label: str = ""
    status: SessionStatus
    duration_ms: int = 0
    raw_purged: bool = False
    master_mp4_name: str | None = None
    master_export_status: MasterExportStatus = "idle"
    master_export_error: str | None = None
    master_subtitle_status: SubtitleStatus = "idle"
    master_subtitle_srt_name: str | None = None
    master_subtitle_txt_name: str | None = None
    master_subtitle_json_name: str | None = None
    master_subtitle_error: str | None = None
    started_at: str
    ended_at: str | None = None
    created_at: str
    updated_at: str
    clip_count: int = 0
    raw_size_bytes: int = 0
    clips_size_bytes: int = 0


class SessionDetailModel(SessionSummaryModel):
    raw_parts: list[RawPartModel] = Field(default_factory=list)
    clips: list[ClipModel] = Field(default_factory=list)
    marks: list[MarkModel] = Field(default_factory=list)


class SessionMarkCreateRequest(BaseModel):
    ts_ms: int | None = Field(default=None, ge=0)


class SessionPreviewInfoModel(BaseModel):
    session_id: str
    duration_ms: int
    orientation: Orientation
    width: int
    height: int
    is_recording: bool
    raw_purged: bool
    has_preview_video: bool
    preview_video_url: str | None = None
    preview_status: PreviewStatus


class FilmstripThumbModel(BaseModel):
    index: int
    ts_ms: int
    url: str


class SessionFilmstripResponseModel(BaseModel):
    session_id: str
    duration_ms: int
    count: int
    thumbs: list[FilmstripThumbModel] = Field(default_factory=list)


class ConnectRequest(BaseModel):
    room_ref: str = Field(min_length=1, max_length=1024)
    room_name: str | None = Field(default=None, max_length=120)


class ConnectResponse(BaseModel):
    platform: str
    room_id: str
    room_ref: str
    room_title: str
    connection_state: ConnectionState
    stream: StreamMetaModel
    candidates_count: int = 1


class RecordStopRequest(BaseModel):
    export_tail: bool | None = None


class SessionSnapshotModel(BaseModel):
    mode: RunMode
    connection_state: ConnectionState
    record_state: RecordState
    platform: str = "douyin"
    room_id: str | None = None
    room_ref: str | None = None
    room_title: str = ""
    stream: StreamMetaModel | None = None
    session_id: str | None = None
    elapsed_ms: int = 0
    cursor_ms: int = 0
    current_segment_ms: int = 0
    bitrate_bps: int = 0
    disk_free_gb: float = 0.0
    disk_warning: bool = False
    marks: list[MarkModel] = Field(default_factory=list)
    gaps: list[GapModel] = Field(default_factory=list)
    clips: list[ClipModel] = Field(default_factory=list)
    last_error: str | None = None


class RecordStartResponse(BaseModel):
    session_id: str
    snapshot: SessionSnapshotModel


class RecordStopResponse(BaseModel):
    session_id: str
    tail_clip: ClipModel | None = None
    snapshot: SessionSnapshotModel


class ResetCursorResponse(BaseModel):
    mark: MarkModel
    cursor_ms: int


class ClipUpdateRequest(BaseModel):
    title: str = Field(min_length=0, max_length=200)
    rename_file: bool = False


class ClipRecutRequest(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    mode: SliceMode | None = None
    create_new: bool = False


class PickDirectoryRequest(BaseModel):
    prompt: str | None = Field(default=None, max_length=120)
    default_path: str | None = Field(default=None, max_length=1024)


class PickDirectoryResponse(BaseModel):
    path: str | None = None
    cancelled: bool = False


class SubtitleSegmentModel(BaseModel):
    index: int
    start_ms: int
    end_ms: int
    text: str


class SubtitleDetailModel(BaseModel):
    target_kind: SubtitleTargetKind
    target_id: str
    session_id: str
    subtitle_status: SubtitleStatus = "idle"
    subtitle_srt_name: str | None = None
    subtitle_txt_name: str | None = None
    subtitle_json_name: str | None = None
    subtitle_error: str | None = None
    version: int = 1
    model: str = ""
    language: str = "Chinese"
    hotwords: list[str] = Field(default_factory=list)
    duration_ms: int = 0
    segments: list[SubtitleSegmentModel] = Field(default_factory=list)


class PurgeRawResponse(BaseModel):
    session_id: str
    freed_bytes: int
    removed_files: int


class OkResponse(BaseModel):
    ok: bool = True


def _default_backoff() -> list[int | float]:
    return [1, 30]


class SettingsModel(BaseModel):
    recordings_dir: str
    default_recordings_dir: str = ""
    slice_mode: SliceMode = "copy"
    min_clip_sec: float = 1.0
    auto_export_tail: bool = True
    prebuffer_gop_sec: float = 3.0
    disk_warn_gb: float = 5.0
    disk_stop_gb: float = 1.0
    reconnect_backoff_sec: list[int | float] = Field(default_factory=_default_backoff)
    raw_retention_days: int = 0
    asr_models_dir: str = ""
    default_asr_models_dir: str = ""
    asr_model_name: str = "Qwen3-ASR-1.7B-6bit"
    asr_hotwords: list[str] = Field(default_factory=list)
    asr_auto_transcribe: bool = False
    asr_provider: AsrProvider = "local_qwen"
    setup_completed: bool = False
    update_repo: str = ""
    auto_download_updates: bool = True
    ui_language: UiLanguage = "auto"


class SettingsUpdateRequest(BaseModel):
    recordings_dir: str | None = None
    slice_mode: SliceMode | None = None
    min_clip_sec: float | None = Field(default=None, ge=0.5, le=10.0)
    auto_export_tail: bool | None = None
    prebuffer_gop_sec: float | None = Field(default=None, ge=1.0, le=10.0)
    disk_warn_gb: float | None = Field(default=None, ge=0.5)
    disk_stop_gb: float | None = Field(default=None, ge=0.2)
    reconnect_backoff_sec: list[int | float] | None = None
    raw_retention_days: int | None = Field(default=None, ge=0, le=3650)
    asr_models_dir: str | None = None
    asr_model_name: str | None = Field(default=None, max_length=120)
    asr_hotwords: list[str] | None = Field(default=None, max_length=150)
    asr_auto_transcribe: bool | None = None
    asr_provider: AsrProvider | None = None
    setup_completed: bool | None = None
    update_repo: str | None = Field(default=None, max_length=200)
    auto_download_updates: bool | None = None
    ui_language: UiLanguage | None = None


class ToolCheckModel(BaseModel):
    ok: bool
    path: str | None = None
    version: str | None = None
    meets_minimum: bool = True
    message: str = ""


class SelfCheckResponse(BaseModel):
    ok: bool
    mode: RunMode
    chrome: ToolCheckModel
    ffmpeg: ToolCheckModel
    ffprobe: ToolCheckModel
    asr: ToolCheckModel
    recordings_dir: str
    disk_free_gb: float
    disk_warn_gb: float
    disk_ok: bool
    proxy_env_detected: list[str] = Field(default_factory=list)


class AsrModelStatusModel(BaseModel):
    models_dir: str
    model_name: str = "Qwen3-ASR-1.7B-6bit"
    qwen_ready: bool
    vad_ready: bool
    mlx_installed: bool
    ready: bool
    download_state: ModelDownloadState = "idle"
    stage: str = ""
    message: str = ""
    downloaded_bytes: int = 0
    total_bytes: int = 0
    percent: float = 0.0
    error: str | None = None
    estimated_size_gb: float = 1.9


class AsrModelDownloadRequest(BaseModel):
    use_mirror: bool = True


class BrowserInstallStatusModel(BaseModel):
    ready: bool
    browser_kind: BrowserKind | None = None
    browser_name: str = ""
    browser_path: str | None = None
    install_state: BrowserInstallState = "idle"
    percent: float = 0.0
    message: str = ""
    error: str | None = None
    estimated_size_mb: int = 160


class SetupStatusResponse(BaseModel):
    setup_completed: bool
    required_ready: bool
    needs_setup: bool
    mode: RunMode
    ffmpeg: ToolCheckModel
    ffprobe: ToolCheckModel
    browser: BrowserInstallStatusModel
    asr_models: AsrModelStatusModel
    recordings_dir: str
    disk_free_gb: float


class UpdateCheckResponse(BaseModel):
    configured: bool
    repo: str = ""
    current_version: str
    latest_version: str | None = None
    has_update: bool = False
    release_name: str = ""
    release_notes: str = ""
    release_url: str | None = None
    download_url: str | None = None
    asset_name: str | None = None
    asset_size_bytes: int | None = None
    published_at: str | None = None
    message: str = ""
    error: str | None = None
    can_self_update: bool = False
    self_update_reason: str | None = None
    update_kind: UpdateKind = "dmg"
    patch_url: str | None = None
    patch_asset_name: str | None = None
    patch_size_bytes: int | None = None
    patch_sha256: str | None = None
    dmg_sha256: str | None = None
    runtime_abi: str | None = None


class UpdateInstallRequest(BaseModel):
    download_url: str | None = Field(default=None, max_length=2048)
    target_version: str | None = Field(default=None, max_length=64)
    asset_name: str | None = Field(default=None, max_length=256)
    update_kind: UpdateKind | None = None
    expected_sha256: str | None = Field(default=None, max_length=128)


class UpdateInstallStatusModel(BaseModel):
    state: UpdateInstallState = "idle"
    can_self_update: bool = False
    self_update_reason: str | None = None
    target_version: str | None = None
    asset_name: str | None = None
    downloaded_bytes: int = 0
    total_bytes: int = 0
    percent: float = 0.0
    speed_bps: float = 0.0
    message: str = ""
    error: str | None = None
    update_kind: UpdateKind | None = None
    source_label: str | None = None
    latest_check: UpdateCheckResponse | None = None


class OpenExternalRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


class SimDropStreamRequest(BaseModel):
    duration_sec: float = Field(default=5.0, ge=0.2, le=60.0)
