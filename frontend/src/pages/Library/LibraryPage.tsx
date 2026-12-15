import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  AlertTriangle,
  Captions,
  ChevronDown,
  Clock,
  Download,
  Film,
  FolderKanban,
  FolderOpen,
  FolderSearch,
  HardDrive,
  Loader2,
  Monitor,
  MoreHorizontal,
  Play,
  RotateCcw,
  Search,
  Smartphone,
  Trash2,
  X,
} from "lucide-react";

import { ClipCard } from "@/components/clips/ClipCard";
import { RecutModal } from "@/components/clips/RecutModal";
import { ClipPlayerModal } from "@/components/video/ClipPlayerModal";
import { SubtitleViewerModal } from "@/components/video/SubtitleViewerModal";
import { api, ApiError } from "@/lib/api";
import {
  cn,
  formatBytes,
  formatDurationMs,
  formatFps,
  formatShanghaiTime,
} from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";
import type { Clip, Orientation, SessionStatus } from "@/types/api";

const SESSION_STATUS_META: Record<
  SessionStatus,
  { label: string; className: string; tooltip?: string }
> = {
  recording: { label: "录制中", className: "bg-red-100 text-red-700" },
  stopped: { label: "已停录", className: "bg-zinc-100 text-zinc-700" },
  ended: { label: "已下播", className: "bg-emerald-100 text-emerald-800" },
  crash_recovered: {
    label: "已自动恢复",
    className: "bg-amber-100 text-amber-800",
    tooltip: "LiveCut 上次意外退出，已恢复本场已录内容",
  },
};

const QUALITY_LABELS: Record<string, string> = {
  ORIGIN: "原画",
  FULL_HD1: "蓝光",
  HD1: "超清",
  SD1: "高清",
  SD2: "标清",
  SNIFFED: "高清",
};

function formatQualityLabel(raw?: string | null): string | null {
  if (!raw) return null;
  const key = raw.trim().toUpperCase();
  return QUALITY_LABELS[key] ?? raw;
}

export function LibraryPage() {
  const queryClient = useQueryClient();

  const [search, setSearch] = useState("");
  const [orientationFilter, setOrientationFilter] = useState<"all" | Orientation>("all");
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);
  const [playingClipId, setPlayingClipId] = useState<string | null>(null);
  const [playingMaster, setPlayingMaster] = useState(false);
  const [masterExportRevision, setMasterExportRevision] = useState(0);
  const [viewingMasterSubtitles, setViewingMasterSubtitles] = useState(false);
  const prevMasterExportStatusRef = useRef<string | null>(null);
  const [recuttingClipId, setRecuttingClipId] = useState<string | null>(null);
  const [confirmPurge, setConfirmPurge] = useState(false);
  const [confirmDeleteSession, setConfirmDeleteSession] = useState(false);
  const [openMenu, setOpenMenu] = useState<"subtitle" | "more" | null>(null);
  const menuContainerRef = useRef<HTMLDivElement | null>(null);

  const sessionsQuery = useQuery({
    queryKey: ["sessions"],
    queryFn: () => api.sessions.list({ limit: 100 }),
    refetchOnWindowFocus: true,
  });

  const filteredSessions = useMemo(() => {
    const items = sessionsQuery.data ?? [];
    const q = search.trim().toLowerCase();
    return items.filter((item) => {
      if (orientationFilter !== "all" && item.orientation !== orientationFilter) {
        return false;
      }
      if (!q) return true;
      return (
        item.room_title.toLowerCase().includes(q) ||
        item.room_id.toLowerCase().includes(q) ||
        item.dir_rel_path.toLowerCase().includes(q)
      );
    });
  }, [sessionsQuery.data, search, orientationFilter]);

  useEffect(() => {
    if (filteredSessions.length === 0) {
      setSelectedSessionId(null);
      return;
    }
    const stillVisible = filteredSessions.some((s) => s.id === selectedSessionId);
    if (!stillVisible) {
      setSelectedSessionId(filteredSessions[0].id);
    }
  }, [filteredSessions, selectedSessionId]);

  useEffect(() => {
    setConfirmPurge(false);
    setConfirmDeleteSession(false);
    setPlayingClipId(null);
    setPlayingMaster(false);
    setViewingMasterSubtitles(false);
    setRecuttingClipId(null);
    setOpenMenu(null);
  }, [selectedSessionId]);

  useEffect(() => {
    if (!openMenu) return;
    const handlePointerDown = (e: MouseEvent) => {
      if (
        menuContainerRef.current &&
        !menuContainerRef.current.contains(e.target as Node)
      ) {
        setOpenMenu(null);
      }
    };
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpenMenu(null);
      }
    };
    document.addEventListener("mousedown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [openMenu]);

  const detailQuery = useQuery({
    queryKey: ["session-detail", selectedSessionId],
    queryFn: () => api.sessions.detail(selectedSessionId!),
    enabled: Boolean(selectedSessionId),
    refetchOnWindowFocus: true,
    refetchInterval: (query) => {
      const data = query.state.data;
      const clips = data?.clips ?? [];
      const hasPendingClips = clips.some((c) => c.status === "queued" || c.status === "exporting");
      const masterExporting = data?.master_export_status === "exporting";
      if (hasPendingClips || masterExporting) return 1500;
      const hasPendingSubtitles =
        data?.master_subtitle_status === "queued" ||
        data?.master_subtitle_status === "running" ||
        clips.some((c) => c.subtitle_status === "queued" || c.subtitle_status === "running");
      return hasPendingSubtitles ? 2000 : false;
    },
  });

  const detail = detailQuery.data;
  const playingClip =
    playingClipId && detail ? detail.clips.find((c) => c.id === playingClipId) ?? null : null;
  const recuttingClip =
    recuttingClipId && detail ? detail.clips.find((c) => c.id === recuttingClipId) ?? null : null;

  const openDirMutation = useMutation({
    mutationFn: (sessionId: string) => api.sessions.openDir(sessionId),
    onSuccess: () => {
      toast.success("已在 Finder 中打开文件夹");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "打开文件夹失败");
    },
  });

  const purgeRawMutation = useMutation({
    mutationFn: (sessionId: string) => api.sessions.purgeRaw(sessionId),
    onSuccess: async (res) => {
      setConfirmPurge(false);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["sessions"] }),
        queryClient.invalidateQueries({ queryKey: ["session-detail", res.session_id] }),
      ]);
      toast.success(`已释放 ${formatBytes(res.freed_bytes)} 空间，切片和整场录像均已保留`);
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "释放空间失败");
    },
  });

  const exportMasterMutation = useMutation({
    mutationFn: (sessionId: string) => api.sessions.exportMaster(sessionId),
    onSuccess: async (updated) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["sessions"] }),
        queryClient.invalidateQueries({ queryKey: ["session-detail", updated.id] }),
      ]);
      if (updated.master_export_status === "exporting") {
        toast.info("正在后台导出整场录像…");
      } else if (updated.master_export_status === "ready") {
        setMasterExportRevision((rev) => rev + 1);
      }
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "导出整场录像失败");
    },
  });

  const revealMasterMutation = useMutation({
    mutationFn: (sessionId: string) => api.sessions.revealMaster(sessionId),
    onSuccess: () => {
      toast.success("已在 Finder 中显示整场录像");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "在 Finder 中显示整场录像失败");
    },
  });

  const transcribeSessionMutation = useMutation({
    mutationFn: (sessionId: string) => api.sessions.transcribe(sessionId),
    onSuccess: async (updated) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["sessions"] }),
        queryClient.invalidateQueries({ queryKey: ["session-detail", updated.id] }),
        queryClient.invalidateQueries({ queryKey: ["subtitles", "session", updated.id] }),
      ]);
      toast.info("正在生成整场字幕，完成后会自动更新");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "生成整场字幕失败");
    },
  });

  const deleteSessionMutation = useMutation({
    mutationFn: (sessionId: string) => api.sessions.delete(sessionId),
    onSuccess: async (_res, deletedSessionId) => {
      setConfirmDeleteSession(false);
      setPlayingClipId(null);
      setPlayingMaster(false);
      setViewingMasterSubtitles(false);
      setRecuttingClipId(null);
      if (selectedSessionId === deletedSessionId) {
        const remaining = filteredSessions.filter((s) => s.id !== deletedSessionId);
        setSelectedSessionId(remaining[0]?.id ?? null);
      }
      queryClient.removeQueries({ queryKey: ["session-detail", deletedSessionId] });
      await queryClient.invalidateQueries({ queryKey: ["sessions"] });
      toast.success("已删除该场直播及其全部文件");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "删除整场失败");
    },
  });

  const syncStoreClip = (clip: Clip) => {
    const store = useRecorderStore.getState();
    if (store.session_id === clip.session_id) {
      store.upsertClipLocal(clip);
    }
  };

  const handleRenameClip = async (clip: Clip, title: string) => {
    try {
      const updated = await api.clips.update(clip.id, { title, rename_file: true });
      syncStoreClip(updated);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] }),
        queryClient.invalidateQueries({ queryKey: ["sessions"] }),
      ]);
      toast.success("已更新切片标题并同步重命名文件");
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "更新切片标题失败");
      throw err;
    }
  };

  const handleRecutSuccess = async (clip: Clip) => {
    syncStoreClip(clip);
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] }),
      queryClient.invalidateQueries({ queryKey: ["sessions"] }),
    ]);
  };

  const handleRetryClip = async (clip: Clip) => {
    try {
      const updated = await api.clips.retry(clip.id);
      syncStoreClip(updated);
      await queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] });
      toast.info(`已重新加入导出队列 #${String(clip.seq_no).padStart(3, "0")}`);
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "重试切片导出失败");
    }
  };

  const handleRevealClip = async (clip: Clip) => {
    try {
      await api.clips.reveal(clip.id);
      toast.success("已在 Finder 中显示切片");
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "在 Finder 中显示失败");
    }
  };

  const handleTranscribeClip = async (clip: Clip) => {
    try {
      const updated = await api.clips.transcribe(clip.id);
      syncStoreClip(updated);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] }),
        queryClient.invalidateQueries({ queryKey: ["subtitles", "clip", clip.id] }),
      ]);
      toast.info(`正在为切片 #${String(clip.seq_no).padStart(3, "0")} 生成字幕…`);
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "生成切片字幕失败");
    }
  };

  const handleDeleteClip = async (clip: Clip) => {
    try {
      await api.clips.delete(clip.id);
      const store = useRecorderStore.getState();
      if (store.session_id === clip.session_id) {
        store.removeClip(clip.id);
      }
      if (playingClipId === clip.id) {
        setPlayingClipId(null);
      }
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] }),
        queryClient.invalidateQueries({ queryKey: ["sessions"] }),
      ]);
      toast.success(`已删除切片 #${String(clip.seq_no).padStart(3, "0")}`);
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "删除切片失败");
    }
  };

  const isMasterExporting = detail?.master_export_status === "exporting";
  const isMasterReady = Boolean(
    detail && detail.master_export_status === "ready" && detail.master_mp4_name
  );

  // Bump revision only when master MP4 actually enters exporting, so re-exports cleanly
  // bust browser media cache while subtitle updates or title edits never remount <video>.
  useEffect(() => {
    const status = detail?.master_export_status ?? null;
    if (status === "exporting" && prevMasterExportStatusRef.current !== "exporting") {
      setMasterExportRevision((rev) => rev + 1);
    }
    prevMasterExportStatusRef.current = status;
  }, [detail?.id, detail?.master_export_status]);

  const masterMediaFingerprint =
    detail && isMasterReady
      ? `${detail.master_mp4_name ?? ""}-${detail.master_export_status}-${detail.duration_ms}-${masterExportRevision}`
      : "";
  const masterSubtitleStatus = detail?.master_subtitle_status ?? "idle";
  const isMasterSubtitleBusy =
    masterSubtitleStatus === "queued" || masterSubtitleStatus === "running";
  const isMasterSubtitleReady = masterSubtitleStatus === "ready";
  const hasMasterSubtitleSource = Boolean(
    detail && (detail.master_mp4_name || !detail.raw_purged)
  );
  const canTranscribeMaster = Boolean(
    detail && hasMasterSubtitleSource && detail.status !== "recording" && !isMasterSubtitleBusy
  );
  const canPurgeRaw = Boolean(
    detail && !detail.raw_purged && detail.status !== "recording" && !isMasterExporting
  );
  const canDeleteSession = Boolean(
    detail && detail.status !== "recording" && !isMasterExporting
  );
  const canExportMaster = Boolean(
    detail && !detail.raw_purged && detail.status !== "recording" && !isMasterExporting
  );
  const detailResolution = detail ? `${detail.width}×${detail.height}` : undefined;
  const detailQualityLabel = formatQualityLabel(detail?.quality_label);
  const fullSessionDirPath =
    detail && detail.base_dir
      ? `${detail.base_dir.replace(/\/+$/, "")}/${detail.dir_rel_path}`
      : detail?.dir_rel_path ?? "";
  const totalOccupiedBytes = detail
    ? (detail.raw_purged ? 0 : detail.raw_size_bytes) + detail.clips_size_bytes
    : 0;

  return (
    <div className="flex h-full min-h-0 flex-col bg-surface-app">
      {/* Header */}
      <header className="flex h-[52px] shrink-0 items-center justify-between border-b border-line bg-surface-panel px-5">
        <div className="flex items-center gap-2.5">
          <FolderKanban className="h-4 w-4 text-ink-secondary" />
          <h1 className="text-[14.5px] font-semibold text-ink">素材库</h1>
          <span className="rounded-md bg-surface-muted px-2 py-0.5 font-mono text-[11.5px] tabular-nums text-ink-secondary">
            {sessionsQuery.data?.length ?? 0} 场
          </span>
        </div>
      </header>

      {/* Split Content */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {/* Left: Sessions List */}
        <aside className="flex w-[340px] shrink-0 flex-col border-r border-line bg-surface-panel">
          <div className="space-y-2 border-b border-line p-3">
            <div className="relative">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-ink-muted" />
              <input
                type="text"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="搜索主播名或房间号…"
                className="h-8 w-full rounded-lg border border-line bg-surface-elevated pl-8 pr-2.5 text-[12.5px] text-ink placeholder:text-ink-muted outline-none focus:border-accent focus:bg-white"
              />
            </div>
            <div className="grid grid-cols-3 gap-1 rounded-lg bg-surface-muted p-0.5 text-[11.5px]">
              {(
                [
                  { id: "all", label: "全部画幅" },
                  { id: "portrait", label: "竖屏" },
                  { id: "landscape", label: "横屏" },
                ] as const
              ).map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setOrientationFilter(tab.id)}
                  className={cn(
                    "rounded-md py-1 font-medium transition-colors",
                    orientationFilter === tab.id
                      ? "bg-white text-ink shadow-sm"
                      : "text-ink-secondary hover:text-ink"
                  )}
                >
                  {tab.label}
                </button>
              ))}
            </div>
          </div>

          <div className="flex-1 space-y-2 overflow-y-auto p-2.5">
            {sessionsQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-12 text-[12.5px] text-ink-muted">
                <Loader2 className="h-4 w-4 animate-spin" />
                <span>加载场次列表…</span>
              </div>
            ) : sessionsQuery.isError ? (
              <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-[12px] text-red-700">
                <div className="flex items-center gap-1.5 font-medium">
                  <AlertCircle className="h-4 w-4 shrink-0" />
                  <span>加载场次失败</span>
                </div>
                <p className="mt-1 opacity-90">{sessionsQuery.error.message}</p>
              </div>
            ) : filteredSessions.length === 0 ? (
              <div className="flex flex-col items-center justify-center rounded-lg border border-dashed border-line px-4 py-12 text-center">
                <Film className="mb-2 h-6 w-6 text-ink-muted" />
                <p className="text-[13px] font-medium text-ink">暂无录制场次</p>
                <p className="mt-1 text-[12px] text-ink-muted">
                  在录制工作台完成录制与切片后，历史场次与切片将自动归档在此处。
                </p>
              </div>
            ) : (
              filteredSessions.map((session) => {
                const selected = session.id === selectedSessionId;
                const statusInfo = SESSION_STATUS_META[session.status];
                return (
                  <button
                    key={session.id}
                    type="button"
                    data-testid={`session-item-${session.id}`}
                    onClick={() => setSelectedSessionId(session.id)}
                    className={cn(
                      "w-full rounded-xl border p-3 text-left transition-all",
                      selected
                        ? "border-zinc-900 bg-zinc-900 text-white shadow-sm"
                        : "border-line bg-surface-elevated/50 text-ink hover:border-line-strong hover:bg-white"
                    )}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <span className="truncate text-[13px] font-semibold">
                        {session.room_title || session.room_id}
                      </span>
                      <span
                        title={statusInfo.tooltip}
                        className={cn(
                          "shrink-0 rounded px-1.5 py-0.5 text-[10.5px] font-medium",
                          selected ? "bg-white/15 text-zinc-100" : statusInfo.className
                        )}
                      >
                        {statusInfo.label}
                      </span>
                    </div>

                    <div
                      className={cn(
                        "mt-1.5 flex items-center gap-1.5 font-mono text-[11px] tabular-nums",
                        selected ? "text-zinc-300" : "text-ink-muted"
                      )}
                    >
                      <span>{formatShanghaiTime(session.started_at)}</span>
                    </div>

                    <div
                      className={cn(
                        "mt-2 flex flex-wrap items-center gap-2 font-mono text-[11px] tabular-nums",
                        selected ? "text-zinc-300" : "text-ink-secondary"
                      )}
                    >
                      <span className="inline-flex items-center gap-1">
                        {session.orientation === "portrait" ? (
                          <Smartphone className="h-3 w-3" />
                        ) : (
                          <Monitor className="h-3 w-3" />
                        )}
                        {session.width}×{session.height}
                      </span>
                      <span>·</span>
                      <span>{formatDurationMs(session.duration_ms)}</span>
                      <span>·</span>
                      <span>{session.clip_count} 切片</span>
                      {session.master_export_status === "exporting" ? (
                        <span
                          className={cn(
                            "rounded px-1.5 py-0.5 font-sans text-[10px] font-medium",
                            selected ? "bg-sky-400/20 text-sky-200" : "bg-sky-100 text-sky-800"
                          )}
                        >
                          导出中
                        </span>
                      ) : session.master_export_status === "ready" && session.master_mp4_name ? (
                        <span
                          title="已导出整场录像"
                          aria-label="已导出整场录像"
                          className={cn(
                            "inline-flex items-center",
                            selected ? "text-emerald-300" : "text-emerald-600"
                          )}
                        >
                          <Film className="h-3.5 w-3.5" />
                        </span>
                      ) : null}
                      {session.master_subtitle_status === "queued" ||
                      session.master_subtitle_status === "running" ? (
                        <span
                          className={cn(
                            "rounded px-1.5 py-0.5 font-sans text-[10px] font-medium",
                            selected ? "bg-sky-400/20 text-sky-200" : "bg-sky-100 text-sky-800"
                          )}
                        >
                          生成字幕中
                        </span>
                      ) : session.master_subtitle_status === "ready" ? (
                        <span
                          title="已有整场字幕"
                          aria-label="已有整场字幕"
                          className={cn(
                            "inline-flex items-center",
                            selected ? "text-emerald-300" : "text-emerald-600"
                          )}
                        >
                          <Captions className="h-3.5 w-3.5" />
                        </span>
                      ) : null}
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </aside>

        {/* Right: Session Detail & Clips */}
        <main className="min-w-0 flex-1 overflow-y-auto p-5">
          {!selectedSessionId ? (
            <div className="flex h-full flex-col items-center justify-center rounded-xl border border-dashed border-line bg-surface-panel/60 p-8 text-center">
              <FolderKanban className="mb-3 h-8 w-8 text-ink-muted" />
              <p className="text-[14px] font-medium text-ink">
                选择左侧的一场直播，查看录像和切片
              </p>
            </div>
          ) : detailQuery.isLoading ? (
            <div className="flex h-full items-center justify-center gap-2 text-[13px] text-ink-muted">
              <Loader2 className="h-4 w-4 animate-spin" />
              <span>正在加载场次详情…</span>
            </div>
          ) : detailQuery.isError || !detail ? (
            <div className="rounded-xl border border-red-200 bg-red-50 p-4 text-[13px] text-red-700">
              无法加载该场次详情：{detailQuery.error?.message ?? "未知错误"}
            </div>
          ) : (
            <div className="mx-auto max-w-5xl space-y-5">
              {/* Session Header Card */}
              <section className="rounded-xl border border-line bg-surface-panel p-4 shadow-sm">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-[16px] font-semibold text-ink">
                        {detail.room_title || detail.room_id}
                      </h2>
                      <span
                        title={SESSION_STATUS_META[detail.status].tooltip}
                        className={cn(
                          "rounded-md px-2 py-0.5 text-[11px] font-medium",
                          SESSION_STATUS_META[detail.status].className
                        )}
                      >
                        {SESSION_STATUS_META[detail.status].label}
                      </span>
                      {detail.raw_purged ? (
                        <span className="rounded-md bg-zinc-100 px-2 py-0.5 text-[11px] font-medium text-zinc-600">
                          已释放空间
                        </span>
                      ) : null}
                      {isMasterReady ? (
                        <span className="rounded-md bg-emerald-100 px-2 py-0.5 text-[11px] font-medium text-emerald-800">
                          整场录像就绪
                        </span>
                      ) : isMasterExporting ? (
                        <span className="inline-flex items-center gap-1 rounded-md bg-sky-100 px-2 py-0.5 text-[11px] font-medium text-sky-800">
                          <Loader2 className="h-3 w-3 animate-spin" />
                          <span>导出中</span>
                        </span>
                      ) : null}
                      {isMasterSubtitleReady ? (
                        <span className="rounded-md bg-emerald-100 px-2 py-0.5 text-[11px] font-medium text-emerald-800">
                          字幕就绪
                        </span>
                      ) : isMasterSubtitleBusy ? (
                        <span className="inline-flex items-center gap-1 rounded-md bg-sky-100 px-2 py-0.5 text-[11px] font-medium text-sky-800">
                          <Loader2 className="h-3 w-3 animate-spin" />
                          <span>生成字幕中</span>
                        </span>
                      ) : null}
                    </div>
                    <p className="mt-1 font-mono text-[12px] text-ink-muted">
                      {formatShanghaiTime(detail.started_at, { withSeconds: true })}
                      {detail.ended_at
                        ? ` — ${formatShanghaiTime(detail.ended_at, { withSeconds: true })}`
                        : ""}
                    </p>
                  </div>

                  {/* Session top action bar: 3 clean groups */}
                  <div ref={menuContainerRef} className="flex flex-wrap items-center gap-2">
                    {/* 1. Primary action: Play full recording / Export full recording / Exporting */}
                    {isMasterExporting ? (
                      <button
                        type="button"
                        data-testid="btn-export-master"
                        disabled
                        className="inline-flex h-8 cursor-not-allowed items-center gap-1.5 rounded-lg border border-sky-200 bg-sky-50 px-3 text-[12px] font-medium text-sky-800"
                      >
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        <span>正在导出整场…</span>
                      </button>
                    ) : isMasterReady ? (
                      <button
                        type="button"
                        data-testid="btn-play-master"
                        onClick={() => {
                          setOpenMenu(null);
                          setPlayingClipId(null);
                          setPlayingMaster(true);
                        }}
                        className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-zinc-900 px-3 text-[12px] font-medium text-white transition-colors hover:bg-zinc-800"
                      >
                        <Play className="h-3.5 w-3.5 fill-current" />
                        <span>播放整场</span>
                      </button>
                    ) : !detail.raw_purged ? (
                      <button
                        type="button"
                        data-testid="btn-export-master"
                        disabled={!canExportMaster || exportMasterMutation.isPending}
                        onClick={() => {
                          setOpenMenu(null);
                          exportMasterMutation.mutate(detail.id);
                        }}
                        title={
                          detail.status === "recording"
                            ? "当前正在录制中，停止录制后可导出整场录像"
                            : "导出完整可播放的整场录像"
                        }
                        className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-zinc-900 px-3 text-[12px] font-medium text-white transition-colors hover:bg-zinc-800 disabled:cursor-not-allowed disabled:bg-surface-elevated disabled:text-ink-muted disabled:opacity-60"
                      >
                        {exportMasterMutation.isPending ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Download className="h-3.5 w-3.5" />
                        )}
                        <span>导出整场录像</span>
                      </button>
                    ) : null}

                    {/* 2. Subtitles dropdown */}
                    {hasMasterSubtitleSource || isMasterSubtitleReady || isMasterSubtitleBusy ? (
                      <div className="relative">
                        <button
                          type="button"
                          data-testid="btn-session-subtitles-menu"
                          aria-expanded={openMenu === "subtitle"}
                          onClick={() =>
                            setOpenMenu((prev) => (prev === "subtitle" ? null : "subtitle"))
                          }
                          className={cn(
                            "inline-flex h-8 items-center gap-1.5 rounded-lg border px-3 text-[12px] font-medium transition-colors",
                            isMasterSubtitleBusy
                              ? "border-sky-200 bg-sky-50 text-sky-800 hover:bg-sky-100"
                              : isMasterSubtitleReady
                                ? "border-emerald-300 bg-emerald-50 text-emerald-900 hover:bg-emerald-100"
                                : "border-line-strong bg-white text-ink hover:bg-surface-elevated"
                          )}
                        >
                          {isMasterSubtitleBusy || transcribeSessionMutation.isPending ? (
                            <Loader2 className="h-3.5 w-3.5 animate-spin" />
                          ) : (
                            <Captions className="h-3.5 w-3.5" />
                          )}
                          <span>{isMasterSubtitleBusy ? "生成字幕中" : "字幕"}</span>
                          <ChevronDown className="h-3.5 w-3.5 opacity-70" />
                        </button>

                        {openMenu === "subtitle" ? (
                          <div
                            role="menu"
                            className="absolute right-0 top-full z-30 mt-1 w-48 rounded-xl border border-line bg-white p-1 text-[12px] shadow-lg"
                          >
                            {isMasterSubtitleBusy ? (
                              <div
                                data-testid="btn-session-subtitles-running"
                                className="flex items-center gap-2 rounded-lg px-2.5 py-2 text-sky-700"
                              >
                                <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
                                <span>正在生成整场字幕…</span>
                              </div>
                            ) : hasMasterSubtitleSource ? (
                              <button
                                type="button"
                                role="menuitem"
                                data-testid="btn-transcribe-session"
                                disabled={!canTranscribeMaster || transcribeSessionMutation.isPending}
                                title={
                                  detail.status === "recording"
                                    ? "当前正在录制中，停止录制后可生成字幕"
                                    : "在本机识别说话内容并生成整场字幕"
                                }
                                onClick={() => {
                                  setOpenMenu(null);
                                  transcribeSessionMutation.mutate(detail.id);
                                }}
                                className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated disabled:cursor-not-allowed disabled:text-ink-muted disabled:opacity-50"
                              >
                                {isMasterSubtitleReady ? (
                                  <RotateCcw className="h-3.5 w-3.5 text-ink-secondary" />
                                ) : (
                                  <Captions className="h-3.5 w-3.5 text-ink-secondary" />
                                )}
                                <span>
                                  {isMasterSubtitleReady ? "重新生成字幕" : "生成整场字幕"}
                                </span>
                              </button>
                            ) : null}

                            {isMasterSubtitleReady ? (
                              <>
                                <button
                                  type="button"
                                  role="menuitem"
                                  data-testid="btn-view-session-subtitles"
                                  onClick={() => {
                                    setOpenMenu(null);
                                    setPlayingClipId(null);
                                    if (isMasterReady) {
                                      setViewingMasterSubtitles(false);
                                      setPlayingMaster(true);
                                    } else {
                                      setPlayingMaster(false);
                                      setViewingMasterSubtitles(true);
                                    }
                                  }}
                                  className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated"
                                >
                                  <Captions className="h-3.5 w-3.5 text-emerald-600" />
                                  <span>查看整场字幕</span>
                                </button>
                                <div className="my-1 border-t border-line" />
                                <a
                                  href={api.sessions.subtitleDownloadUrl(detail.id, "srt")}
                                  download={detail.master_subtitle_srt_name ?? undefined}
                                  role="menuitem"
                                  data-testid="btn-download-session-srt"
                                  onClick={() => setOpenMenu(null)}
                                  className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated"
                                >
                                  <Download className="h-3.5 w-3.5 text-ink-secondary" />
                                  <span>下载 .SRT</span>
                                </a>
                                <a
                                  href={api.sessions.subtitleDownloadUrl(detail.id, "txt")}
                                  download={detail.master_subtitle_txt_name ?? undefined}
                                  role="menuitem"
                                  data-testid="btn-download-session-txt"
                                  onClick={() => setOpenMenu(null)}
                                  className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated"
                                >
                                  <Download className="h-3.5 w-3.5 text-ink-secondary" />
                                  <span>下载 .TXT</span>
                                </a>
                              </>
                            ) : null}
                          </div>
                        ) : null}
                      </div>
                    ) : null}

                    {/* 3. Overflow menu */}
                    <div className="relative">
                      <button
                        type="button"
                        data-testid="btn-session-more-menu"
                        aria-label="更多操作"
                        aria-expanded={openMenu === "more"}
                        onClick={() => setOpenMenu((prev) => (prev === "more" ? null : "more"))}
                        className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-line-strong bg-white text-ink-secondary transition-colors hover:bg-surface-elevated hover:text-ink"
                      >
                        <MoreHorizontal className="h-4 w-4" />
                      </button>

                      {openMenu === "more" ? (
                        <div
                          role="menu"
                          className="absolute right-0 top-full z-30 mt-1 w-52 rounded-xl border border-line bg-white p-1 text-[12px] shadow-lg"
                        >
                          <button
                            type="button"
                            role="menuitem"
                            data-testid="btn-library-open-dir"
                            disabled={openDirMutation.isPending}
                            title={fullSessionDirPath || undefined}
                            onClick={() => {
                              setOpenMenu(null);
                              openDirMutation.mutate(detail.id);
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated disabled:opacity-50"
                          >
                            <FolderOpen className="h-3.5 w-3.5 text-ink-secondary" />
                            <span>打开文件夹</span>
                          </button>

                          {isMasterReady ? (
                            <button
                              type="button"
                              role="menuitem"
                              data-testid="btn-reveal-master"
                              disabled={revealMasterMutation.isPending}
                              onClick={() => {
                                setOpenMenu(null);
                                revealMasterMutation.mutate(detail.id);
                              }}
                              className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated disabled:opacity-50"
                            >
                              <FolderSearch className="h-3.5 w-3.5 text-ink-secondary" />
                              <span>在 Finder 中显示整场录像</span>
                            </button>
                          ) : null}

                          {isMasterReady && !detail.raw_purged && detail.status !== "recording" ? (
                            <button
                              type="button"
                              role="menuitem"
                              data-testid="btn-reexport-master"
                              disabled={exportMasterMutation.isPending}
                              onClick={() => {
                                setOpenMenu(null);
                                exportMasterMutation.mutate(detail.id);
                              }}
                              className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated disabled:opacity-50"
                            >
                              <RotateCcw className="h-3.5 w-3.5 text-ink-secondary" />
                              <span>重新导出整场录像</span>
                            </button>
                          ) : null}

                          <div className="my-1 border-t border-line" />

                          {!detail.raw_purged ? (
                            <button
                              type="button"
                              role="menuitem"
                              data-testid="btn-library-purge-raw"
                              disabled={!canPurgeRaw || purgeRawMutation.isPending}
                              title={
                                detail.status === "recording"
                                  ? "当前正在录制中，停止后可释放空间"
                                  : isMasterExporting
                                    ? "正在导出整场录像，请稍候"
                                    : undefined
                              }
                              onClick={() => {
                                setOpenMenu(null);
                                setConfirmDeleteSession(false);
                                setConfirmPurge(true);
                              }}
                              className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-amber-700 transition-colors hover:bg-amber-50 disabled:cursor-not-allowed disabled:text-ink-muted disabled:opacity-50"
                            >
                              <HardDrive className="h-3.5 w-3.5" />
                              <span>释放空间</span>
                            </button>
                          ) : null}

                          <button
                            type="button"
                            role="menuitem"
                            data-testid="btn-library-delete-session"
                            disabled={!canDeleteSession || deleteSessionMutation.isPending}
                            title={
                              detail.status === "recording"
                                ? "正在录制中的直播不可删除"
                                : isMasterExporting
                                  ? "正在导出整场录像，请稍候"
                                  : undefined
                            }
                            onClick={() => {
                              setOpenMenu(null);
                              setConfirmPurge(false);
                              setConfirmDeleteSession(true);
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-red-600 transition-colors hover:bg-red-50 disabled:cursor-not-allowed disabled:text-ink-muted disabled:opacity-50"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                            <span>删除整场</span>
                          </button>
                        </div>
                      ) : null}
                    </div>
                  </div>
                </div>

                {/* Master export error banner */}
                {detail.master_export_status === "failed" && detail.master_export_error ? (
                  <div
                    data-testid="master-export-error"
                    className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-red-200 bg-red-50 px-3.5 py-2 text-[12px] text-red-700"
                  >
                    <div className="flex items-start gap-2">
                      <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
                      <span>整场录像导出失败：{detail.master_export_error}</span>
                    </div>
                    {canExportMaster ? (
                      <button
                        type="button"
                        disabled={exportMasterMutation.isPending}
                        onClick={() => exportMasterMutation.mutate(detail.id)}
                        className="inline-flex h-7 shrink-0 items-center gap-1 rounded-lg bg-red-600 px-2.5 text-[11.5px] font-medium text-white hover:bg-red-700 disabled:opacity-50"
                      >
                        <RotateCcw className="h-3 w-3" />
                        <span>重试导出</span>
                      </button>
                    ) : null}
                  </div>
                ) : null}

                {/* Master subtitle error banner */}
                {masterSubtitleStatus === "failed" && detail.master_subtitle_error ? (
                  <div
                    data-testid="master-subtitle-error"
                    className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-red-200 bg-red-50 px-3.5 py-2 text-[12px] text-red-700"
                  >
                    <div className="flex items-start gap-2">
                      <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
                      <span>整场字幕生成失败：{detail.master_subtitle_error}</span>
                    </div>
                    {canTranscribeMaster ? (
                      <button
                        type="button"
                        disabled={transcribeSessionMutation.isPending}
                        onClick={() => transcribeSessionMutation.mutate(detail.id)}
                        className="inline-flex h-7 shrink-0 items-center gap-1 rounded-lg bg-red-600 px-2.5 text-[11.5px] font-medium text-white hover:bg-red-700 disabled:opacity-50"
                      >
                        <RotateCcw className="h-3 w-3" />
                        <span>重新生成</span>
                      </button>
                    ) : null}
                  </div>
                ) : null}

                {/* Inline secondary confirmation banner for deleting whole session */}
                {confirmDeleteSession && canDeleteSession ? (
                  <div
                    data-testid="delete-session-confirm"
                    className="mt-3 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-red-300 bg-red-50/90 px-3.5 py-2.5 text-[12.5px] text-red-950"
                  >
                    <div className="flex items-start gap-2">
                      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-red-600" />
                      <div>
                        <p className="font-semibold">确认删除整场直播？此操作无法撤销</p>
                        <p className="mt-0.5 text-[11.5px] text-red-800">
                          将永久删除本场的全部文件，包括整场录像和 {detail.clips.length} 个切片。
                        </p>
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      <button
                        type="button"
                        disabled={deleteSessionMutation.isPending}
                        onClick={() => setConfirmDeleteSession(false)}
                        className="inline-flex h-8 items-center gap-1 rounded-lg border border-red-300 bg-white px-2.5 text-[12px] font-medium text-red-900 hover:bg-red-50"
                      >
                        <X className="h-3.5 w-3.5" />
                        <span>取消</span>
                      </button>
                      <button
                        type="button"
                        data-testid="btn-confirm-delete-session"
                        disabled={deleteSessionMutation.isPending}
                        onClick={() => deleteSessionMutation.mutate(detail.id)}
                        className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-red-600 px-3 text-[12px] font-medium text-white transition-colors hover:bg-red-700 disabled:opacity-50"
                      >
                        {deleteSessionMutation.isPending ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Trash2 className="h-3.5 w-3.5" />
                        )}
                        <span>确认删除整场</span>
                      </button>
                    </div>
                  </div>
                ) : null}

                {/* Inline secondary confirmation banner for freeing space */}
                {confirmPurge && canPurgeRaw ? (
                  <div
                    data-testid="purge-raw-confirm"
                    className="mt-3 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-300 bg-amber-50/90 px-3.5 py-2.5 text-[12.5px] text-amber-950"
                  >
                    <div className="flex items-start gap-2">
                      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
                      <p className="leading-relaxed text-amber-900">
                        删除本场的原始录制文件，可释放{" "}
                        <span className="font-mono font-semibold">
                          {formatBytes(detail.raw_size_bytes)}
                        </span>
                        。已导出的 {detail.clips.length} 个切片和整场录像都会保留。删除后，本场切片将不能再调整或重试导出。
                      </p>
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      <button
                        type="button"
                        disabled={purgeRawMutation.isPending}
                        onClick={() => setConfirmPurge(false)}
                        className="inline-flex h-8 items-center gap-1 rounded-lg border border-amber-300 bg-white px-2.5 text-[12px] font-medium text-amber-900 hover:bg-amber-50"
                      >
                        <span>取消</span>
                      </button>
                      <button
                        type="button"
                        data-testid="btn-confirm-purge-raw"
                        disabled={purgeRawMutation.isPending}
                        onClick={() => purgeRawMutation.mutate(detail.id)}
                        className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-amber-600 px-3 text-[12px] font-medium text-white transition-colors hover:bg-amber-700 disabled:opacity-50"
                      >
                        {purgeRawMutation.isPending ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : null}
                        <span>释放空间</span>
                      </button>
                    </div>
                  </div>
                ) : null}

                {/* Stream specs pills */}
                <div className="mt-3 flex flex-wrap items-center gap-2 font-mono text-[11.5px] tabular-nums text-ink-secondary">
                  <span className="rounded-md border border-line bg-surface-elevated px-2.5 py-1">
                    {detail.orientation === "portrait" ? "竖屏" : "横屏"} {detail.width}×
                    {detail.height}
                  </span>
                  <span
                    title={
                      detail.video_codec
                        ? `视频编码：${detail.video_codec.toUpperCase()}`
                        : undefined
                    }
                    className="rounded-md border border-line bg-surface-elevated px-2.5 py-1"
                  >
                    {formatFps(detail.fps)}
                    {detailQualityLabel ? ` · ${detailQualityLabel}` : ""}
                  </span>
                </div>

                {/* Metrics grid (3 crisp summary stats) */}
                <div className="mt-3.5 grid grid-cols-3 gap-3">
                  <div className="rounded-lg border border-line bg-surface-elevated p-2.5">
                    <div className="flex items-center gap-1.5 text-[11px] text-ink-muted">
                      <Clock className="h-3.5 w-3.5" />
                      <span>录制时长</span>
                    </div>
                    <div className="mt-1 font-mono text-[14px] font-semibold tabular-nums text-ink">
                      {formatDurationMs(detail.duration_ms)}
                    </div>
                  </div>
                  <div className="rounded-lg border border-line bg-surface-elevated p-2.5">
                    <div className="flex items-center gap-1.5 text-[11px] text-ink-muted">
                      <Film className="h-3.5 w-3.5" />
                      <span>切片数量</span>
                    </div>
                    <div className="mt-1 font-mono text-[14px] font-semibold tabular-nums text-ink">
                      {detail.clips.length} 个
                      {detail.clips_size_bytes > 0
                        ? ` (${formatBytes(detail.clips_size_bytes)})`
                        : ""}
                    </div>
                  </div>
                  <div className="rounded-lg border border-line bg-surface-elevated p-2.5">
                    <div className="flex items-center gap-1.5 text-[11px] text-ink-muted">
                      <HardDrive className="h-3.5 w-3.5" />
                      <span>空间占用</span>
                    </div>
                    <div
                      title={
                        detail.raw_purged
                          ? "原始录制文件已释放"
                          : `切片 ${formatBytes(detail.clips_size_bytes)}，原始录制文件 ${formatBytes(detail.raw_size_bytes)}`
                      }
                      className="mt-1 font-mono text-[14px] font-semibold tabular-nums text-ink"
                    >
                      {formatBytes(totalOccupiedBytes)}
                    </div>
                  </div>
                </div>
              </section>

              {/* Clips Section (reusing ClipCard + ClipPlayerModal) */}
              <section className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-[13.5px] font-semibold text-ink">
                    本场切片（{detail.clips.length}）
                  </h3>
                </div>

                {detail.clips.length === 0 ? (
                  <div className="rounded-xl border border-dashed border-line bg-surface-panel p-8 text-center text-[12.5px] text-ink-muted">
                    这场直播还没有切片
                  </div>
                ) : (
                  <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                    {detail.clips.map((clip) => (
                      <ClipCard
                        key={clip.id}
                        clip={clip}
                        orientation={detail.orientation}
                        resolution={detailResolution}
                        rawPurged={detail.raw_purged}
                        onPlay={(c) => {
                          setPlayingMaster(false);
                          setViewingMasterSubtitles(false);
                          setPlayingClipId(c.id);
                        }}
                        onRename={handleRenameClip}
                        onRetry={handleRetryClip}
                        onReveal={handleRevealClip}
                        onDelete={handleDeleteClip}
                        onTranscribe={handleTranscribeClip}
                        onOpenSubtitles={(c) => {
                          setPlayingMaster(false);
                          setViewingMasterSubtitles(false);
                          setPlayingClipId(c.id);
                        }}
                        onRecut={
                          !detail.raw_purged && detail.status !== "recording"
                            ? (c) => setRecuttingClipId(c.id)
                            : undefined
                        }
                      />
                    ))}
                  </div>
                )}
              </section>
            </div>
          )}
        </main>
      </div>

      {/* Built-in Range video playback modal (clip mode) */}
      <ClipPlayerModal
        clip={playingClip}
        orientation={detail?.orientation ?? "landscape"}
        resolution={detailResolution}
        subtitleTarget={
          playingClip
            ? {
                kind: "clip",
                id: playingClip.id,
                status: playingClip.subtitle_status,
                error: playingClip.subtitle_error,
                onTriggerTranscribe: () => handleTranscribeClip(playingClip),
              }
            : undefined
        }
        onClose={() => setPlayingClipId(null)}
        onReveal={handleRevealClip}
      />

      {/* Built-in Range video playback modal (full-session recording mode) */}
      <ClipPlayerModal
        mediaUrl={
          playingMaster && detail && isMasterReady
            ? api.sessions.masterMediaUrl(detail.id, masterMediaFingerprint)
            : null
        }
        mediaKey={
          playingMaster && detail && isMasterReady
            ? `${detail.id}-${masterMediaFingerprint}`
            : undefined
        }
        title={detail ? `${detail.room_title || detail.room_id} · 整场录像` : "整场录像"}
        subtitle={detail ? `时长 ${formatDurationMs(detail.duration_ms)}` : undefined}
        badge="整场录像"
        orientation={detail?.orientation ?? "landscape"}
        resolution={detailResolution}
        subtitleTarget={
          detail
            ? {
                kind: "session",
                id: detail.id,
                status: detail.master_subtitle_status,
                error: detail.master_subtitle_error,
                onTriggerTranscribe: async () => {
                  try {
                    await transcribeSessionMutation.mutateAsync(detail.id);
                  } catch {
                    // Error toast already shown by transcribeSessionMutation.onError
                  }
                },
              }
            : undefined
        }
        onClose={() => setPlayingMaster(false)}
        onReveal={
          detail
            ? async () => {
                try {
                  await revealMasterMutation.mutateAsync(detail.id);
                } catch {
                  // Error toast already shown by revealMasterMutation.onError
                }
              }
            : undefined
        }
      />

      {/* Pure Subtitle Viewer Modal (when session subtitles exist without full recording) */}
      <SubtitleViewerModal
        open={viewingMasterSubtitles && Boolean(detail)}
        title={detail ? `${detail.room_title || detail.room_id} · 整场字幕` : "整场字幕"}
        subtitle={detail ? `时长 ${formatDurationMs(detail.duration_ms)}` : undefined}
        badge="整场字幕"
        target={
          detail
            ? {
                kind: "session",
                id: detail.id,
                status: detail.master_subtitle_status,
                error: detail.master_subtitle_error,
                onTriggerTranscribe: async () => {
                  try {
                    await transcribeSessionMutation.mutateAsync(detail.id);
                  } catch {
                    // Error toast already shown by transcribeSessionMutation.onError
                  }
                },
              }
            : null
        }
        onClose={() => setViewingMasterSubtitles(false)}
      />

      {/* Recut modal */}
      <RecutModal
        clip={recuttingClip}
        sessionDurationMs={detail?.duration_ms ?? 0}
        onClose={() => setRecuttingClipId(null)}
        onSuccess={handleRecutSuccess}
      />
    </div>
  );
}
