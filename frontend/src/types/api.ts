/**
 * Shared TypeScript contracts aligned 1:1 with backend:
 * - backend/app/schemas/models.py
 * - backend/app/schemas/ws_console.py
 */

export type RunMode = "real" | "sim";
export type Orientation = "portrait" | "landscape";
export type ProtocolKind = "flv" | "hls";
export type SliceMode = "copy" | "smart_cut";
export type ConnectionState = "idle" | "connecting" | "previewing" | "reconnecting" | "ended";
export type RecordState = "stopped" | "recording";
export type SessionStatus = "recording" | "stopped" | "ended" | "crash_recovered";
export type ClipStatus = "queued" | "exporting" | "ready" | "failed";
export type MasterExportStatus = "idle" | "exporting" | "ready" | "failed";
export type SubtitleStatus = "idle" | "queued" | "running" | "ready" | "failed";
export type SubtitleTargetKind = "clip" | "session";
export type SubtitleFormat = "srt" | "txt" | "json";
export type ModelDownloadState = "idle" | "downloading" | "ready" | "failed" | "cancelled";
export type BrowserKind = "chrome" | "msedge" | "chromium";
export type BrowserInstallState = "idle" | "installing" | "ready" | "failed" | "cancelled";
export type UpdateInstallState =
  | "idle"
  | "downloading"
  | "verifying"
  | "ready_to_restart"
  | "installing"
  | "restarting"
  | "failed"
  | "cancelled";
export type AsrProvider = "local_qwen" | "cloud_api";
export type UiLanguage = "auto" | "zh-CN" | "en-US";
export type MarkKind = "cut" | "skip" | "mark";
export type PreviewStatus = "ready" | "recording_live" | "unavailable";
export type AlertLevel = "info" | "warning" | "error";

export interface LiveCutDesktopBridge {
  isElectron: boolean;
  platform: string;
  hasCustomTitlebar?: boolean;
  setLanguage: (lang: UiLanguage) => void;
  hideWindow: () => void;
  openExternal: (url: string) => Promise<void>;
  isFullScreen?: () => Promise<boolean>;
  onFullScreenChange?: (callback: (isFullScreen: boolean) => void) => () => void;
}

declare global {
  interface Window {
    livecutDesktop?: LiveCutDesktopBridge;
  }
}

export interface StreamMeta {
  stream_url: string;
  protocol: ProtocolKind;
  quality_label: string;
  coded_width: number;
  coded_height: number;
  rotation: number;
  display_width: number;
  display_height: number;
  orientation: Orientation;
  fps: number;
  video_codec: string;
  audio_codec: string;
  bitrate_bps: number;
}

export interface SavedRoom {
  room_id: string;
  platform: string;
  room_ref: string;
  name: string;
  archived: boolean;
  last_used_at: string;
  created_at: string;
  updated_at: string;
}

export interface RoomUpdateRequest {
  name: string;
}

export interface Mark {
  id: string;
  kind: MarkKind;
  ts_ms: number;
  clip_id: string | null;
}

export interface Gap {
  start_ms: number;
  end_ms: number;
  duration_ms: number;
}

export interface RawPart {
  id: string;
  session_id: string;
  part_index: number;
  file_name: string;
  logical_start_ms: number;
  logical_end_ms: number;
  duration_ms: number;
  gap_before_ms: number;
  size_bytes: number;
  keyframes_ms: number[];
  created_at: string;
}

export interface Clip {
  id: string;
  session_id: string;
  seq_no: number;
  title: string;
  start_ms: number;
  end_ms: number;
  duration_ms: number;
  actual_start_ms: number | null;
  actual_end_ms: number | null;
  mode: SliceMode;
  has_gap: boolean;
  gap_ms: number;
  file_name: string;
  thumb_name: string | null;
  size_bytes: number;
  status: ClipStatus;
  error: string | null;
  subtitle_status: SubtitleStatus;
  subtitle_srt_name: string | null;
  subtitle_txt_name: string | null;
  subtitle_json_name: string | null;
  subtitle_error: string | null;
  created_at: string;
  updated_at: string;
}

export interface SessionSummary {
  id: string;
  platform: string;
  room_id: string;
  room_ref: string;
  room_title: string;
  dir_rel_path: string;
  base_dir: string;
  orientation: Orientation;
  width: number;
  height: number;
  coded_width: number;
  coded_height: number;
  rotation: number;
  fps: number;
  video_codec: string;
  audio_codec: string;
  quality_label: string;
  status: SessionStatus;
  duration_ms: number;
  raw_purged: boolean;
  master_mp4_name: string | null;
  master_export_status: MasterExportStatus;
  master_export_error: string | null;
  master_subtitle_status: SubtitleStatus;
  master_subtitle_srt_name: string | null;
  master_subtitle_txt_name: string | null;
  master_subtitle_json_name: string | null;
  master_subtitle_error: string | null;
  started_at: string;
  ended_at: string | null;
  created_at: string;
  updated_at: string;
  clip_count: number;
  raw_size_bytes: number;
  clips_size_bytes: number;
}

export interface SessionDetail extends SessionSummary {
  raw_parts: RawPart[];
  clips: Clip[];
  marks: Mark[];
}

export interface SessionPreviewInfo {
  session_id: string;
  duration_ms: number;
  orientation: Orientation;
  width: number;
  height: number;
  is_recording: boolean;
  raw_purged: boolean;
  has_preview_video: boolean;
  preview_video_url: string | null;
  preview_status: PreviewStatus;
}

export interface FilmstripThumb {
  index: number;
  ts_ms: number;
  url: string;
}

export interface SessionFilmstripResponse {
  session_id: string;
  duration_ms: number;
  count: number;
  thumbs: FilmstripThumb[];
}

export interface ConnectRequest {
  room_ref: string;
  room_name?: string | null;
}

export interface ConnectResponse {
  platform: string;
  room_id: string;
  room_ref: string;
  room_title: string;
  connection_state: ConnectionState;
  stream: StreamMeta;
  candidates_count: number;
}

export interface RecordStopRequest {
  export_tail?: boolean | null;
}

export interface RecordStartResponse {
  session_id: string;
  snapshot: SessionSnapshot;
}

export interface RecordStopResponse {
  session_id: string;
  tail_clip: Clip | null;
  snapshot: SessionSnapshot;
}

export interface ResetCursorResponse {
  mark: Mark;
  cursor_ms: number;
}

export interface ClipUpdateRequest {
  title: string;
  rename_file?: boolean;
}

export interface ClipRecutRequest {
  start_ms: number;
  end_ms: number;
  mode?: SliceMode | null;
  create_new?: boolean;
}

export interface PickDirectoryRequest {
  prompt?: string | null;
  default_path?: string | null;
}

export interface PickDirectoryResponse {
  path: string | null;
  cancelled: boolean;
}

export interface SubtitleSegment {
  index: number;
  start_ms: number;
  end_ms: number;
  text: string;
}

export interface SubtitleDetail {
  target_kind: SubtitleTargetKind;
  target_id: string;
  session_id: string;
  subtitle_status: SubtitleStatus;
  subtitle_srt_name: string | null;
  subtitle_txt_name: string | null;
  subtitle_json_name: string | null;
  subtitle_error: string | null;
  version: number;
  model: string;
  language: string;
  hotwords: string[];
  duration_ms: number;
  segments: SubtitleSegment[];
}

export interface PurgeRawResponse {
  session_id: string;
  freed_bytes: number;
  removed_files: number;
}

export interface OkResponse {
  ok: boolean;
}

export interface SessionSnapshot {
  mode: RunMode;
  connection_state: ConnectionState;
  record_state: RecordState;
  platform: string;
  room_id: string | null;
  room_ref: string | null;
  room_title: string;
  stream: StreamMeta | null;
  session_id: string | null;
  elapsed_ms: number;
  cursor_ms: number;
  current_segment_ms: number;
  bitrate_bps: number;
  disk_free_gb: number;
  disk_warning: boolean;
  marks: Mark[];
  gaps: Gap[];
  clips: Clip[];
  last_error: string | null;
}

export interface Settings {
  recordings_dir: string;
  default_recordings_dir: string;
  slice_mode: SliceMode;
  min_clip_sec: number;
  auto_export_tail: boolean;
  prebuffer_gop_sec: number;
  disk_warn_gb: number;
  disk_stop_gb: number;
  reconnect_backoff_sec: number[];
  raw_retention_days: number;
  asr_models_dir: string;
  default_asr_models_dir: string;
  asr_model_name: string;
  asr_hotwords: string[];
  asr_auto_transcribe: boolean;
  asr_provider: AsrProvider;
  setup_completed: boolean;
  update_repo: string;
  auto_download_updates?: boolean;
  ui_language?: UiLanguage;
}

export interface SettingsUpdateRequest {
  recordings_dir?: string;
  slice_mode?: SliceMode;
  min_clip_sec?: number;
  auto_export_tail?: boolean;
  prebuffer_gop_sec?: number;
  disk_warn_gb?: number;
  disk_stop_gb?: number;
  reconnect_backoff_sec?: number[];
  raw_retention_days?: number;
  asr_models_dir?: string;
  asr_model_name?: string;
  asr_hotwords?: string[];
  asr_auto_transcribe?: boolean;
  asr_provider?: AsrProvider;
  setup_completed?: boolean;
  update_repo?: string;
  auto_download_updates?: boolean;
  ui_language?: UiLanguage;
}

export interface ToolCheck {
  ok: boolean;
  path: string | null;
  version: string | null;
  meets_minimum: boolean;
  message: string;
}

export interface SelfCheckResponse {
  ok: boolean;
  mode: RunMode;
  chrome: ToolCheck;
  ffmpeg: ToolCheck;
  ffprobe: ToolCheck;
  asr: ToolCheck;
  recordings_dir: string;
  disk_free_gb: number;
  disk_warn_gb: number;
  disk_ok: boolean;
  proxy_env_detected: string[];
}

export interface AsrModelStatus {
  models_dir: string;
  model_name: string;
  qwen_ready: boolean;
  vad_ready: boolean;
  mlx_installed: boolean;
  ready: boolean;
  download_state: ModelDownloadState;
  stage: string;
  message: string;
  downloaded_bytes: number;
  total_bytes: number;
  percent: number;
  error: string | null;
  estimated_size_gb: number;
}

export interface AsrModelDownloadRequest {
  use_mirror?: boolean;
}

export interface BrowserInstallStatus {
  ready: boolean;
  browser_kind: BrowserKind | null;
  browser_name: string;
  browser_path: string | null;
  install_state: BrowserInstallState;
  percent: number;
  message: string;
  error: string | null;
  estimated_size_mb: number;
}

export interface SetupStatus {
  setup_completed: boolean;
  required_ready: boolean;
  needs_setup: boolean;
  mode: RunMode;
  ffmpeg: ToolCheck;
  ffprobe: ToolCheck;
  browser: BrowserInstallStatus;
  asr_models: AsrModelStatus;
  recordings_dir: string;
  disk_free_gb: number;
}

export interface UpdateCheckResponse {
  configured: boolean;
  repo: string;
  current_version: string;
  latest_version: string | null;
  has_update: boolean;
  release_name: string;
  release_notes: string;
  release_url: string | null;
  download_url: string | null;
  asset_name: string | null;
  asset_size_bytes: number | null;
  published_at: string | null;
  message: string;
  error: string | null;
  can_self_update?: boolean;
  self_update_reason?: string | null;
  update_kind?: "patch" | "dmg";
  patch_url?: string | null;
  patch_asset_name?: string | null;
  patch_size_bytes?: number | null;
  patch_sha256?: string | null;
  dmg_sha256?: string | null;
  runtime_abi?: string | null;
}

export interface UpdateInstallStatusModel {
  state: UpdateInstallState;
  can_self_update: boolean;
  self_update_reason: string | null;
  target_version: string | null;
  asset_name: string | null;
  downloaded_bytes: number;
  total_bytes: number;
  percent: number;
  speed_bps: number;
  message: string;
  error: string | null;
  update_kind?: "patch" | "dmg" | null;
  source_label?: string | null;
  latest_check?: UpdateCheckResponse | null;
}

export interface UpdateInstallRequest {
  download_url?: string | null;
  target_version?: string | null;
  asset_name?: string | null;
  update_kind?: "patch" | "dmg" | null;
  expected_sha256?: string | null;
}

export interface OpenExternalRequest {
  url: string;
}

export interface SimDropStreamRequest {
  duration_sec?: number;
}

export interface SimDropStreamResponse {
  ok: boolean;
  duration_sec: number;
}

// ---------------------------------------------------------------- /ws/console

export interface SessionStateEvent {
  connection_state: ConnectionState;
  record_state: RecordState;
  platform: string;
  room_id: string | null;
  room_ref: string | null;
  room_title: string;
  session_id: string | null;
  stream: StreamMeta | null;
  last_error: string | null;
}

export interface RecordTickEvent {
  elapsed_ms: number;
  cursor_ms: number;
  current_segment_ms: number;
  bitrate_bps: number;
  disk_free_gb: number;
}

export interface MarkAddedEvent {
  mark: Mark;
  cursor_ms: number;
}

export interface MarkRemovedEvent {
  session_id: string;
  mark_id: string;
}

export interface ClipUpdatedEvent {
  clip: Clip;
}

export interface AlertEvent {
  id: string;
  level: AlertLevel;
  kind: string;
  message: string;
  active: boolean;
}

export interface SessionMasterUpdatedEvent {
  session_id: string;
  master_export_status: MasterExportStatus;
  master_mp4_name: string | null;
  master_export_error: string | null;
}

export interface SubtitleUpdatedEvent {
  target_kind: SubtitleTargetKind;
  target_id: string;
  session_id: string;
  subtitle_status: SubtitleStatus;
  subtitle_srt_name: string | null;
  subtitle_txt_name: string | null;
  subtitle_json_name: string | null;
  subtitle_error: string | null;
}

export type WsConsoleFrame =
  | { type: "init_snapshot"; seq: number; ts: string; data: SessionSnapshot }
  | { type: "session_state"; seq: number; ts: string; data: SessionStateEvent }
  | { type: "record_tick"; seq: number; ts: string; data: RecordTickEvent }
  | { type: "mark_added"; seq: number; ts: string; data: MarkAddedEvent }
  | { type: "mark_removed"; seq: number; ts: string; data: MarkRemovedEvent }
  | { type: "clip_updated"; seq: number; ts: string; data: ClipUpdatedEvent }
  | { type: "session_master_updated"; seq: number; ts: string; data: SessionMasterUpdatedEvent }
  | { type: "subtitle_updated"; seq: number; ts: string; data: SubtitleUpdatedEvent }
  | { type: "model_download_updated"; seq: number; ts: string; data: AsrModelStatus }
  | { type: "browser_install_updated"; seq: number; ts: string; data: BrowserInstallStatus }
  | { type: "app_update_progress"; seq: number; ts: string; data: UpdateInstallStatusModel }
  | { type: "alert"; seq: number; ts: string; data: AlertEvent }
  | { type: "pong"; seq: number; ts: string; data: Record<string, never> };
