import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  AlertTriangle,
  Check,
  Clock,
  Film,
  FolderKanban,
  FolderOpen,
  HardDrive,
  Layers,
  Loader2,
  Monitor,
  RefreshCw,
  Search,
  Smartphone,
  Trash2,
  X,
} from "lucide-react";

import { ClipCard } from "@/components/clips/ClipCard";
import { ClipPlayerModal } from "@/components/video/ClipPlayerModal";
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

const SESSION_STATUS_META: Record<SessionStatus, { label: string; className: string }> = {
  recording: { label: "录制中", className: "bg-red-100 text-red-700" },
  stopped: { label: "已停录", className: "bg-zinc-100 text-zinc-700" },
  ended: { label: "已下播", className: "bg-emerald-100 text-emerald-800" },
  crash_recovered: { label: "异常恢复", className: "bg-amber-100 text-amber-800" },
};

export function LibraryPage() {
  const queryClient = useQueryClient();

  const [search, setSearch] = useState("");
  const [orientationFilter, setOrientationFilter] = useState<"all" | Orientation>("all");
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);
  const [playingClipId, setPlayingClipId] = useState<string | null>(null);
  const [confirmPurge, setConfirmPurge] = useState(false);

  const sessionsQuery = useQuery({
    queryKey: ["sessions"],
    queryFn: () => api.sessions.list({ limit: 100 }),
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
    setPlayingClipId(null);
  }, [selectedSessionId]);

  const detailQuery = useQuery({
    queryKey: ["session-detail", selectedSessionId],
    queryFn: () => api.sessions.detail(selectedSessionId!),
    enabled: Boolean(selectedSessionId),
    refetchInterval: (query) => {
      const clips = query.state.data?.clips ?? [];
      const hasPending = clips.some((c) => c.status === "queued" || c.status === "exporting");
      return hasPending ? 1500 : false;
    },
  });

  const detail = detailQuery.data;
  const playingClip =
    playingClipId && detail ? detail.clips.find((c) => c.id === playingClipId) ?? null : null;

  const openDirMutation = useMutation({
    mutationFn: (sessionId: string) => api.sessions.openDir(sessionId),
    onSuccess: () => {
      toast.success("已在 Finder 中打开场次文件夹");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "打开场次文件夹失败");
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
      toast.success(
        `已释放 ${formatBytes(res.freed_bytes)} 母带空间（清理 ${res.removed_files} 个分段），全部切片已保留`
      );
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "清理母带失败");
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
      const updated = await api.clips.update(clip.id, { title });
      syncStoreClip(updated);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] }),
        queryClient.invalidateQueries({ queryKey: ["sessions"] }),
      ]);
      toast.success("已更新切片标题");
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "更新切片标题失败");
      throw err;
    }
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
      toast.success("已在 Finder 中定位该切片文件");
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "Finder 定位失败");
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

  const canPurgeRaw = Boolean(detail && !detail.raw_purged && detail.status !== "recording");
  const detailResolution = detail ? `${detail.width}×${detail.height}` : undefined;

  return (
    <div className="flex h-full min-h-0 flex-col bg-surface-app">
      {/* Header */}
      <header className="flex h-[52px] shrink-0 items-center justify-between border-b border-line bg-surface-panel px-5">
        <div className="flex items-center gap-2.5">
          <FolderKanban className="h-4 w-4 text-ink-secondary" />
          <h1 className="text-[14.5px] font-semibold text-ink">素材与场次库</h1>
          <span className="rounded-md bg-surface-muted px-2 py-0.5 font-mono text-[11.5px] tabular-nums text-ink-secondary">
            {sessionsQuery.data?.length ?? 0} 场
          </span>
        </div>

        <button
          type="button"
          onClick={() => {
            void sessionsQuery.refetch();
            if (selectedSessionId) void detailQuery.refetch();
          }}
          disabled={sessionsQuery.isFetching}
          className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-line bg-surface-elevated px-3 text-[12px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
        >
          <RefreshCw
            className={cn("h-3.5 w-3.5", sessionsQuery.isFetching && "animate-spin")}
          />
          <span>刷新列表</span>
        </button>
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
                placeholder="搜索主播名、房间号或目录…"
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
              <p className="text-[14px] font-medium text-ink">选择一场录制记录查看详情</p>
              <p className="mt-1 max-w-sm text-[12.5px] text-ink-muted">
                这里将展示该场次的原生画幅参数、物理母带分段信息以及所有已导出的独立切片。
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
                        className={cn(
                          "rounded-md px-2 py-0.5 text-[11px] font-medium",
                          SESSION_STATUS_META[detail.status].className
                        )}
                      >
                        {SESSION_STATUS_META[detail.status].label}
                      </span>
                      {detail.raw_purged ? (
                        <span className="rounded-md bg-zinc-100 px-2 py-0.5 text-[11px] font-medium text-zinc-600">
                          母带已清理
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

                  {/* Session top action bar */}
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      data-testid="btn-library-open-dir"
                      disabled={openDirMutation.isPending}
                      onClick={() => openDirMutation.mutate(detail.id)}
                      className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-line-strong bg-white px-3 text-[12px] font-medium text-ink transition-colors hover:bg-surface-elevated disabled:opacity-50"
                    >
                      {openDirMutation.isPending ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <FolderOpen className="h-3.5 w-3.5" />
                      )}
                      <span>打开场次文件夹</span>
                    </button>

                    <button
                      type="button"
                      data-testid="btn-library-purge-raw"
                      disabled={!canPurgeRaw || purgeRawMutation.isPending}
                      onClick={() => setConfirmPurge(true)}
                      title={
                        detail.raw_purged
                          ? "该场次母带已清理"
                          : detail.status === "recording"
                            ? "当前场次正在录制中，停录后方可清理母带"
                            : "删除 raw/*.flv 母带以释放磁盘空间，保留所有已导出切片"
                      }
                      className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-amber-300 bg-amber-50 px-3 text-[12px] font-medium text-amber-900 transition-colors hover:bg-amber-100 disabled:cursor-not-allowed disabled:border-line disabled:bg-surface-elevated disabled:text-ink-muted disabled:opacity-60"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                      <span>
                        {detail.raw_purged ? "母带已清理" : "清理本场母带（保留全部切片）"}
                      </span>
                    </button>
                  </div>
                </div>

                {/* Inline secondary confirmation banner for purging raw files */}
                {confirmPurge && canPurgeRaw ? (
                  <div
                    data-testid="purge-raw-confirm"
                    className="mt-3 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-300 bg-amber-50/90 px-3.5 py-2.5 text-[12.5px] text-amber-950"
                  >
                    <div className="flex items-start gap-2">
                      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
                      <div>
                        <p className="font-semibold">
                          确认清理本场母带？预计释放{" "}
                          <span className="font-mono">{formatBytes(detail.raw_size_bytes)}</span>{" "}
                          磁盘空间
                        </p>
                        <p className="mt-0.5 text-[11.5px] text-amber-800">
                          仅删除 raw/*.flv 原始母带，所有已导出的 {detail.clips.length} 段 MP4 切片将完整保留（清理后无法对失败切片重试或微调重切）。
                        </p>
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      <button
                        type="button"
                        data-testid="btn-confirm-purge-raw"
                        disabled={purgeRawMutation.isPending}
                        onClick={() => purgeRawMutation.mutate(detail.id)}
                        className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-amber-600 px-3 text-[12px] font-medium text-white transition-colors hover:bg-amber-700 disabled:opacity-50"
                      >
                        {purgeRawMutation.isPending ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Check className="h-3.5 w-3.5" />
                        )}
                        <span>确认释放空间</span>
                      </button>
                      <button
                        type="button"
                        disabled={purgeRawMutation.isPending}
                        onClick={() => setConfirmPurge(false)}
                        className="inline-flex h-8 items-center gap-1 rounded-lg border border-amber-300 bg-white px-2.5 text-[12px] font-medium text-amber-900 hover:bg-amber-50"
                      >
                        <X className="h-3.5 w-3.5" />
                        <span>取消</span>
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
                  <span className="rounded-md border border-line bg-surface-elevated px-2.5 py-1">
                    {formatFps(detail.fps)} · {(detail.video_codec || "—").toUpperCase()}
                    {detail.quality_label ? ` · ${detail.quality_label.toUpperCase()}` : ""}
                  </span>
                </div>

                {/* Metrics grid */}
                <div className="mt-3.5 grid grid-cols-2 gap-3 sm:grid-cols-4">
                  <div className="rounded-lg border border-line bg-surface-elevated p-2.5">
                    <div className="flex items-center gap-1.5 text-[11px] text-ink-muted">
                      <Clock className="h-3.5 w-3.5" />
                      <span>录制总时长</span>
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
                      {detail.clips.length} 段 ({formatBytes(detail.clips_size_bytes)})
                    </div>
                  </div>
                  <div className="rounded-lg border border-line bg-surface-elevated p-2.5">
                    <div className="flex items-center gap-1.5 text-[11px] text-ink-muted">
                      <Layers className="h-3.5 w-3.5" />
                      <span>母带分段</span>
                    </div>
                    <div className="mt-1 font-mono text-[14px] font-semibold tabular-nums text-ink">
                      {detail.raw_parts.length} 段
                    </div>
                  </div>
                  <div className="rounded-lg border border-line bg-surface-elevated p-2.5">
                    <div className="flex items-center gap-1.5 text-[11px] text-ink-muted">
                      <HardDrive className="h-3.5 w-3.5" />
                      <span>母带占用</span>
                    </div>
                    <div className="mt-1 font-mono text-[14px] font-semibold tabular-nums text-ink">
                      {detail.raw_purged ? "已释放" : formatBytes(detail.raw_size_bytes)}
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
                  <span className="font-mono text-[11.5px] text-ink-muted">
                    目录：{detail.dir_rel_path}
                  </span>
                </div>

                {detail.clips.length === 0 ? (
                  <div className="rounded-xl border border-dashed border-line bg-surface-panel p-8 text-center text-[12.5px] text-ink-muted">
                    该场次暂未导出切片文件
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
                        onPlay={(c) => setPlayingClipId(c.id)}
                        onRename={handleRenameClip}
                        onRetry={handleRetryClip}
                        onReveal={handleRevealClip}
                        onDelete={handleDeleteClip}
                      />
                    ))}
                  </div>
                )}
              </section>

              {/* Raw Parts Table (when present) */}
              {detail.raw_parts.length > 0 ? (
                <section className="space-y-2.5">
                  <h3 className="text-[13.5px] font-semibold text-ink">
                    物理母带分段（{detail.raw_parts.length}）
                  </h3>
                  <div className="overflow-hidden rounded-xl border border-line bg-surface-panel shadow-sm">
                    <table className="w-full text-left text-[12px]">
                      <thead className="border-b border-line bg-surface-elevated text-[11px] text-ink-muted">
                        <tr>
                          <th className="px-3.5 py-2 font-medium">分段</th>
                          <th className="px-3.5 py-2 font-medium">文件名</th>
                          <th className="px-3.5 py-2 font-medium">逻辑区间</th>
                          <th className="px-3.5 py-2 font-medium">时长</th>
                          <th className="px-3.5 py-2 font-medium">体积</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-line font-mono tabular-nums text-ink-secondary">
                        {detail.raw_parts.map((part) => (
                          <tr key={part.id}>
                            <td className="px-3.5 py-2">#{part.part_index}</td>
                            <td className="px-3.5 py-2 text-ink">{part.file_name}</td>
                            <td className="px-3.5 py-2">
                              {formatDurationMs(part.logical_start_ms)} →{" "}
                              {formatDurationMs(part.logical_end_ms)}
                            </td>
                            <td className="px-3.5 py-2">{formatDurationMs(part.duration_ms)}</td>
                            <td className="px-3.5 py-2">
                              {detail.raw_purged ? "已清理" : formatBytes(part.size_bytes)}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </section>
              ) : null}
            </div>
          )}
        </main>
      </div>

      {/* Built-in Range video playback modal */}
      <ClipPlayerModal
        clip={playingClip}
        orientation={detail?.orientation ?? "landscape"}
        resolution={detailResolution}
        onClose={() => setPlayingClipId(null)}
        onReveal={handleRevealClip}
      />
    </div>
  );
}
