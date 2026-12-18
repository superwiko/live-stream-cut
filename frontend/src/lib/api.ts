import { getActiveLocale, translate } from "@/i18n";
import type {
  AsrModelDownloadRequest,
  AsrModelStatus,
  BrowserInstallStatus,
  Clip,
  ClipRecutRequest,
  ClipUpdateRequest,
  ConnectRequest,
  ConnectResponse,
  Mark,
  OkResponse,
  OpenExternalRequest,
  PickDirectoryRequest,
  PickDirectoryResponse,
  PurgeRawResponse,
  RecordStartResponse,
  RecordStopResponse,
  ResetCursorResponse,
  RoomUpdateRequest,
  SavedRoom,
  SelfCheckResponse,
  SessionDetail,
  SessionFilmstripResponse,
  SessionPreviewInfo,
  SessionSnapshot,
  SessionSummary,
  Settings,
  SettingsUpdateRequest,
  SetupStatus,
  SimDropStreamResponse,
  SubtitleDetail,
  SubtitleFormat,
  UpdateCheckResponse,
  UpdateInstallRequest,
  UpdateInstallStatusModel,
} from "@/types/api";

export class ApiError extends Error {
  status: number;
  detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (!headers.has("Accept-Language")) {
    headers.set("Accept-Language", getActiveLocale());
  }
  if (init?.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const response = await fetch(path, {
    ...init,
    headers,
  });

  if (!response.ok) {
    let detail = translate("errors.requestFailed");
    try {
      const data = (await response.json()) as { detail?: unknown };
      if (typeof data.detail === "string" && data.detail.trim()) {
        detail = data.detail;
      } else if (Array.isArray(data.detail) && data.detail.length > 0) {
        const first = data.detail[0] as { msg?: string };
        if (first?.msg) detail = first.msg;
      }
    } catch {
      const text = await response.text().catch(() => "");
      if (text.trim()) detail = text.trim();
    }
    throw new ApiError(response.status, detail);
  }

  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

export const api = {
  rooms: {
    list(): Promise<SavedRoom[]> {
      return request<SavedRoom[]>("/api/rooms");
    },
    rename(roomId: string, body: RoomUpdateRequest): Promise<SavedRoom> {
      return request<SavedRoom>(`/api/rooms/${encodeURIComponent(roomId)}`, {
        method: "PATCH",
        body: JSON.stringify(body),
      });
    },
    remove(roomId: string): Promise<OkResponse> {
      return request<OkResponse>(`/api/rooms/${encodeURIComponent(roomId)}`, {
        method: "DELETE",
      });
    },
  },

  session: {
    connect(body: ConnectRequest): Promise<ConnectResponse> {
      return request<ConnectResponse>("/api/session/connect", {
        method: "POST",
        body: JSON.stringify(body),
      });
    },
    disconnect(): Promise<SessionSnapshot> {
      return request<SessionSnapshot>("/api/session/disconnect", {
        method: "POST",
      });
    },
    snapshot(): Promise<SessionSnapshot> {
      return request<SessionSnapshot>("/api/session/snapshot");
    },
    startRecord(): Promise<RecordStartResponse> {
      return request<RecordStartResponse>("/api/session/record/start", {
        method: "POST",
      });
    },
    stopRecord(exportTail?: boolean): Promise<RecordStopResponse> {
      return request<RecordStopResponse>("/api/session/record/stop", {
        method: "POST",
        ...(exportTail !== undefined ? { body: JSON.stringify({ export_tail: exportTail }) } : {}),
      });
    },
    cut(): Promise<Clip> {
      return request<Clip>("/api/session/cut", {
        method: "POST",
      });
    },
    resetCursor(): Promise<ResetCursorResponse> {
      return request<ResetCursorResponse>("/api/session/reset-cursor", {
        method: "POST",
      });
    },
    addMark(tsMs?: number): Promise<Mark> {
      return request<Mark>("/api/session/mark", {
        method: "POST",
        ...(tsMs !== undefined ? { body: JSON.stringify({ ts_ms: Math.round(tsMs) }) } : {}),
      });
    },
  },

  sessions: {
    list(params?: { limit?: number; offset?: number }): Promise<SessionSummary[]> {
      const qs = new URLSearchParams();
      if (params?.limit !== undefined) qs.set("limit", String(params.limit));
      if (params?.offset !== undefined) qs.set("offset", String(params.offset));
      const suffix = qs.toString() ? `?${qs.toString()}` : "";
      return request<SessionSummary[]>(`/api/sessions${suffix}`);
    },
    detail(sessionId: string): Promise<SessionDetail> {
      return request<SessionDetail>(`/api/sessions/${encodeURIComponent(sessionId)}`);
    },
    openDir(sessionId: string): Promise<OkResponse> {
      return request<OkResponse>(`/api/sessions/${encodeURIComponent(sessionId)}/open-dir`, {
        method: "POST",
      });
    },
    purgeRaw(sessionId: string): Promise<PurgeRawResponse> {
      return request<PurgeRawResponse>(`/api/sessions/${encodeURIComponent(sessionId)}/purge-raw`, {
        method: "POST",
      });
    },
    exportMaster(sessionId: string): Promise<SessionSummary> {
      return request<SessionSummary>(
        `/api/sessions/${encodeURIComponent(sessionId)}/export-master`,
        {
          method: "POST",
        }
      );
    },
    masterMediaUrl(sessionId: string, version?: string | number): string {
      const base = `/api/sessions/${encodeURIComponent(sessionId)}/master/media`;
      if (version !== undefined && version !== "") {
        return `${base}?v=${encodeURIComponent(String(version))}`;
      }
      return base;
    },
    revealMaster(sessionId: string): Promise<OkResponse> {
      return request<OkResponse>(`/api/sessions/${encodeURIComponent(sessionId)}/master/reveal`, {
        method: "POST",
      });
    },
    transcribe(sessionId: string): Promise<SessionSummary> {
      return request<SessionSummary>(`/api/sessions/${encodeURIComponent(sessionId)}/subtitles`, {
        method: "POST",
      });
    },
    getSubtitles(sessionId: string): Promise<SubtitleDetail> {
      return request<SubtitleDetail>(`/api/sessions/${encodeURIComponent(sessionId)}/subtitles`);
    },
    subtitleDownloadUrl(sessionId: string, format: SubtitleFormat = "srt"): string {
      return `/api/sessions/${encodeURIComponent(sessionId)}/subtitles/download?format=${encodeURIComponent(format)}`;
    },
    delete(sessionId: string): Promise<OkResponse> {
      return request<OkResponse>(`/api/sessions/${encodeURIComponent(sessionId)}`, {
        method: "DELETE",
      });
    },
    addMark(sessionId: string, tsMs: number): Promise<Mark> {
      return request<Mark>(`/api/sessions/${encodeURIComponent(sessionId)}/marks`, {
        method: "POST",
        body: JSON.stringify({ ts_ms: Math.round(tsMs) }),
      });
    },
    deleteMark(sessionId: string, markId: string): Promise<OkResponse> {
      return request<OkResponse>(
        `/api/sessions/${encodeURIComponent(sessionId)}/marks/${encodeURIComponent(markId)}`,
        {
          method: "DELETE",
        }
      );
    },
    preparePreview(sessionId: string): Promise<SessionPreviewInfo> {
      return request<SessionPreviewInfo>(
        `/api/sessions/${encodeURIComponent(sessionId)}/preview/prepare`,
        {
          method: "POST",
        }
      );
    },
    getFilmstrip(sessionId: string, count = 16): Promise<SessionFilmstripResponse> {
      const qs = new URLSearchParams({ count: String(Math.round(count)) });
      return request<SessionFilmstripResponse>(
        `/api/sessions/${encodeURIComponent(sessionId)}/preview/filmstrip?${qs.toString()}`
      );
    },
    previewMediaUrl(sessionId: string, version?: string | number): string {
      const base = `/api/sessions/${encodeURIComponent(sessionId)}/preview/media`;
      if (version !== undefined && version !== "") {
        return `${base}?v=${encodeURIComponent(String(version))}`;
      }
      return base;
    },
    previewFrameUrl(sessionId: string, tsMs: number): string {
      const safeTs = Math.max(0, Math.round(tsMs));
      return `/api/sessions/${encodeURIComponent(sessionId)}/preview/frame?ts_ms=${safeTs}`;
    },
  },

  clips: {
    update(clipId: string, body: ClipUpdateRequest): Promise<Clip> {
      return request<Clip>(`/api/clips/${encodeURIComponent(clipId)}`, {
        method: "PATCH",
        body: JSON.stringify(body),
      });
    },
    retry(clipId: string): Promise<Clip> {
      return request<Clip>(`/api/clips/${encodeURIComponent(clipId)}/retry`, {
        method: "POST",
      });
    },
    recut(clipId: string, body: ClipRecutRequest): Promise<Clip> {
      return request<Clip>(`/api/clips/${encodeURIComponent(clipId)}/recut`, {
        method: "POST",
        body: JSON.stringify(body),
      });
    },
    delete(clipId: string): Promise<OkResponse> {
      return request<OkResponse>(`/api/clips/${encodeURIComponent(clipId)}`, {
        method: "DELETE",
      });
    },
    reveal(clipId: string): Promise<OkResponse> {
      return request<OkResponse>(`/api/clips/${encodeURIComponent(clipId)}/reveal`, {
        method: "POST",
      });
    },
    mediaUrl(clipId: string, version?: string | number): string {
      const base = `/api/clips/${encodeURIComponent(clipId)}/media`;
      if (version !== undefined && version !== "") {
        return `${base}?v=${encodeURIComponent(String(version))}`;
      }
      return base;
    },
    thumbUrl(clipId: string, version?: string | number): string {
      const base = `/api/clips/${encodeURIComponent(clipId)}/thumb`;
      if (version !== undefined && version !== "") {
        return `${base}?v=${encodeURIComponent(String(version))}`;
      }
      return base;
    },
    transcribe(clipId: string): Promise<Clip> {
      return request<Clip>(`/api/clips/${encodeURIComponent(clipId)}/subtitles`, {
        method: "POST",
      });
    },
    getSubtitles(clipId: string): Promise<SubtitleDetail> {
      return request<SubtitleDetail>(`/api/clips/${encodeURIComponent(clipId)}/subtitles`);
    },
    subtitleDownloadUrl(clipId: string, format: SubtitleFormat = "srt"): string {
      return `/api/clips/${encodeURIComponent(clipId)}/subtitles/download?format=${encodeURIComponent(format)}`;
    },
  },

  settings: {
    get(): Promise<Settings> {
      return request<Settings>("/api/settings");
    },
    update(body: SettingsUpdateRequest): Promise<Settings> {
      return request<Settings>("/api/settings", {
        method: "PUT",
        body: JSON.stringify(body),
      });
    },
    pickDirectory(body?: PickDirectoryRequest): Promise<PickDirectoryResponse> {
      return request<PickDirectoryResponse>("/api/settings/pick-directory", {
        method: "POST",
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      });
    },
    openRecordingsDir(): Promise<OkResponse> {
      return request<OkResponse>("/api/settings/open-recordings-dir", {
        method: "POST",
      });
    },
    openStorageSettings(): Promise<OkResponse> {
      return request<OkResponse>("/api/settings/open-storage-settings", {
        method: "POST",
      });
    },
    openAsrModelsDir(): Promise<OkResponse> {
      return request<OkResponse>("/api/settings/open-asr-models-dir", {
        method: "POST",
      });
    },
    selfCheck(): Promise<SelfCheckResponse> {
      return request<SelfCheckResponse>("/api/settings/self-check");
    },
    asrModelsStatus(): Promise<AsrModelStatus> {
      return request<AsrModelStatus>("/api/settings/asr-models/status");
    },
    downloadAsrModels(body?: AsrModelDownloadRequest): Promise<AsrModelStatus> {
      return request<AsrModelStatus>("/api/settings/asr-models/download", {
        method: "POST",
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      });
    },
    cancelAsrModelsDownload(): Promise<AsrModelStatus> {
      return request<AsrModelStatus>("/api/settings/asr-models/cancel", {
        method: "POST",
      });
    },
    uninstallAsrModels(): Promise<AsrModelStatus> {
      return request<AsrModelStatus>("/api/settings/asr-models/uninstall", {
        method: "POST",
      });
    },
  },

  setup: {
    status(): Promise<SetupStatus> {
      return request<SetupStatus>("/api/setup/status");
    },
    complete(): Promise<SetupStatus> {
      return request<SetupStatus>("/api/setup/complete", {
        method: "POST",
      });
    },
    installBrowser(): Promise<BrowserInstallStatus> {
      return request<BrowserInstallStatus>("/api/setup/install-browser", {
        method: "POST",
      });
    },
    cancelBrowserInstall(): Promise<BrowserInstallStatus> {
      return request<BrowserInstallStatus>("/api/setup/cancel-browser-install", {
        method: "POST",
      });
    },
  },

  app: {
    checkUpdate(repo?: string): Promise<UpdateCheckResponse> {
      const cleaned = repo?.trim();
      const suffix = cleaned ? `?repo=${encodeURIComponent(cleaned)}` : "";
      return request<UpdateCheckResponse>(`/api/app/check-update${suffix}`);
    },
    updateStatus(): Promise<UpdateInstallStatusModel> {
      return request<UpdateInstallStatusModel>("/api/app/update/status");
    },
    installUpdate(body?: UpdateInstallRequest): Promise<UpdateInstallStatusModel> {
      return request<UpdateInstallStatusModel>("/api/app/update/install", {
        method: "POST",
        body: JSON.stringify(body ?? {}),
      });
    },
    applyUpdate(): Promise<UpdateInstallStatusModel> {
      return request<UpdateInstallStatusModel>("/api/app/update/apply", {
        method: "POST",
      });
    },
    cancelUpdate(): Promise<UpdateInstallStatusModel> {
      return request<UpdateInstallStatusModel>("/api/app/update/cancel", {
        method: "POST",
      });
    },
    openExternal(url: string): Promise<OkResponse> {
      const body: OpenExternalRequest = { url };
      return request<OkResponse>("/api/app/open-external", {
        method: "POST",
        body: JSON.stringify(body),
      });
    },
    closeWindow(): Promise<OkResponse> {
      return request<OkResponse>("/api/app/window/close", {
        method: "POST",
      });
    },
  },

  sim: {
    dropStream(durationSec = 5.0): Promise<SimDropStreamResponse> {
      return request<SimDropStreamResponse>("/api/sim/drop-stream", {
        method: "POST",
        body: JSON.stringify({ duration_sec: durationSec }),
      });
    },
  },
};
