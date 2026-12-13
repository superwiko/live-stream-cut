import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Circle,
  Film,
  Flag,
  FolderOpen,
  HardDrive,
  Link2,
  Loader2,
  Monitor,
  PlugZap,
  Scissors,
  Smartphone,
  Unplug,
  WifiOff,
  X,
} from "lucide-react";

import { AdaptiveLivePlayer } from "@/components/video/AdaptiveLivePlayer";
import { api, ApiError } from "@/lib/api";
import {
  cn,
  formatBitrate,
  formatBytes,
  formatDurationMs,
  formatFps,
} from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";
import type { Clip, ClipStatus } from "@/types/api";

const CLIP_STATUS_LABEL: Record<ClipStatus, { text: string; className: string }> = {
  queued: { text: "排队中", className: "bg-zinc-100 text-zinc-700" },
  exporting: { text: "导出中…", className: "bg-sky-100 text-sky-800" },
  ready: { text: "已就绪", className: "bg-emerald-100 text-emerald-800" },
  failed: { text: "导出失败", className: "bg-red-100 text-red-700" },
};

function ClipCard({ clip }: { clip: Clip }) {
  const statusInfo = CLIP_STATUS_LABEL[clip.status];
  return (
    <div className="rounded-lg border border-line bg-surface-panel p-2.5 shadow-sm transition-colors hover:border-line-strong">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-center gap-1.5">
            <span className="rounded bg-surface-muted px-1.5 py-0.5 font-mono text-[10.5px] font-semibold text-ink-secondary">
              #{String(clip.seq_no).padStart(3, "0")}
            </span>
            <span className="truncate text-[12.5px] font-medium text-ink">
              {clip.title || clip.file_name}
            </span>
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[11px] tabular-nums text-ink-muted">
            <span>
              {formatDurationMs(clip.start_ms)} → {formatDurationMs(clip.end_ms)}
            </span>
            <span>·</span>
            <span>{formatDurationMs(clip.duration_ms)}</span>
            {clip.size_bytes > 0 ? (
              <>
                <span>·</span>
                <span>{formatBytes(clip.size_bytes)}</span>
              </>
            ) : null}
          </div>
        </div>
        <span
          className={cn(
            "shrink-0 rounded-md px-1.5 py-0.5 text-[10.5px] font-medium",
            statusInfo.className
          )}
        >
          {statusInfo.text}
        </span>
      </div>
      {clip.has_gap ? (
        <div className="mt-1.5 text-[11px] text-amber-700">
          含 {Math.max(1, Math.round(clip.gap_ms / 1000))} 秒断流区间
        </div>
      ) : null}
      {clip.error ? (
        <div className="mt-1.5 truncate text-[11px] text-red-600" title={clip.error}>
          {clip.error}
        </div>
      ) : null}
    </div>
  );
}

export function StudioPage() {
  const queryClient = useQueryClient();

  const mode = useRecorderStore((s) => s.mode);
  const connectionState = useRecorderStore((s) => s.connection_state);
  const recordState = useRecorderStore((s) => s.record_state);
  const platform = useRecorderStore((s) => s.platform);
  const roomId = useRecorderStore((s) => s.room_id);
  const roomTitle = useRecorderStore((s) => s.room_title);
  const stream = useRecorderStore((s) => s.stream);
  const elapsedMs = useRecorderStore((s) => s.elapsed_ms);
  const cursorMs = useRecorderStore((s) => s.cursor_ms);
  const currentSegmentMs = useRecorderStore((s) => s.current_segment_ms);
  const bitrateBps = useRecorderStore((s) => s.bitrate_bps);
  const diskFreeGb = useRecorderStore((s) => s.disk_free_gb);
  const diskWarning = useRecorderStore((s) => s.disk_warning);
  const marks = useRecorderStore((s) => s.marks);
  const clips = useRecorderStore((s) => s.clips);
  const alerts = useRecorderStore((s) => s.alerts);
  const dismissAlert = useRecorderStore((s) => s.dismissAlert);
  const applySnapshot = useRecorderStore((s) => s.applySnapshot);

  const [roomInput, setRoomInput] = useState("");
  const [selectedRoomId, setSelectedRoomId] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);

  const isConnected = connectionState === "previewing" || connectionState === "reconnecting";
  const isConnecting = connectionState === "connecting";

  const roomsQuery = useQuery({
    queryKey: ["rooms"],
    queryFn: () => api.rooms.list(),
    staleTime: 15_000,
  });

  const connectMutation = useMutation({
    mutationFn: (ref: string) => api.session.connect({ room_ref: ref }),
    onMutate: () => {
      setActionError(null);
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["rooms"] });
      const snap = await api.session.snapshot().catch(() => null);
      if (snap) applySnapshot(snap);
    },
    onError: (err) => {
      setActionError(err instanceof ApiError ? err.detail : "连接直播间失败，请稍后重试");
    },
  });

  const disconnectMutation = useMutation({
    mutationFn: () => api.session.disconnect(),
    onMutate: () => {
      setActionError(null);
    },
    onSuccess: (snapshot) => {
      applySnapshot(snapshot);
    },
    onError: (err) => {
      setActionError(err instanceof ApiError ? err.detail : "断开连接失败");
    },
  });

  const dropStreamMutation = useMutation({
    mutationFn: () => api.sim.dropStream(5.0),
    onMutate: () => {
      setActionError(null);
    },
    onError: (err) => {
      setActionError(err instanceof ApiError ? err.detail : "触发模拟断流失败");
    },
  });

  const handleConnectSubmit = (e: FormEvent) => {
    e.preventDefault();
    const target = roomInput.trim();
    if (!target || connectMutation.isPending || isConnecting) return;
    connectMutation.mutate(target);
  };

  const handleQuickSimConnect = (ref: "sim:portrait" | "sim:landscape") => {
    if (connectMutation.isPending || isConnecting) return;
    setRoomInput(ref);
    setSelectedRoomId("");
    connectMutation.mutate(ref);
  };

  const handleSavedRoomChange = (value: string) => {
    setSelectedRoomId(value);
    const found = roomsQuery.data?.find((r) => r.room_id === value);
    if (found) {
      setRoomInput(found.room_ref);
    }
  };

  const busyConnecting = connectMutation.isPending || isConnecting;
  const cursorPct = elapsedMs > 0 ? Math.min(100, Math.max(0, (cursorMs / elapsedMs) * 100)) : 0;

  return (
    <div className="flex h-full min-h-0 flex-col bg-surface-app">
      {/* Top Connection & Status Bar */}
      <header className="shrink-0 border-b border-line bg-surface-panel px-4 py-2.5">
        {!isConnected ? (
          <form
            onSubmit={handleConnectSubmit}
            className="flex flex-wrap items-center gap-2"
            data-testid="connect-bar"
          >
            {/* Saved rooms quick-select */}
            <div className="relative shrink-0">
              <select
                aria-label="常用直播间快选"
                data-testid="select-saved-room"
                value={selectedRoomId}
                onChange={(e) => handleSavedRoomChange(e.target.value)}
                disabled={busyConnecting}
                className="h-9 max-w-[180px] rounded-lg border border-line bg-surface-elevated pl-2.5 pr-7 text-[12.5px] font-medium text-ink outline-none transition-colors hover:border-line-strong focus:border-accent disabled:opacity-60"
              >
                <option value="">常用直播间…</option>
                {(roomsQuery.data ?? []).map((room) => (
                  <option key={room.room_id} value={room.room_id}>
                    {room.name || room.room_id}
                  </option>
                ))}
              </select>
            </div>

            {/* Room URL / ID input */}
            <div className="relative min-w-[240px] flex-1">
              <Link2 className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-muted" />
              <input
                type="text"
                data-testid="input-room-ref"
                value={roomInput}
                onChange={(e) => {
                  setRoomInput(e.target.value);
                  if (selectedRoomId) setSelectedRoomId("");
                }}
                disabled={busyConnecting}
                placeholder={
                  mode === "sim"
                    ? "输入 sim:portrait / sim:landscape 或抖音直播间链接"
                    : "粘贴抖音直播间链接、分享口令或输入房间号…"
                }
                className="h-9 w-full rounded-lg border border-line bg-surface-elevated pl-8 pr-3 text-[13px] text-ink placeholder:text-ink-muted outline-none transition-colors hover:border-line-strong focus:border-accent focus:bg-white disabled:opacity-60"
              />
            </div>

            {/* Connect primary CTA */}
            <button
              type="submit"
              data-testid="btn-connect"
              disabled={!roomInput.trim() || busyConnecting}
              className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg bg-zinc-900 px-3.5 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {busyConnecting ? (
                <>
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  <span>侦察连接中…</span>
                </>
              ) : (
                <>
                  <PlugZap className="h-3.5 w-3.5" />
                  <span>连接直播间</span>
                </>
              )}
            </button>

            {/* Sim quick-connect buttons */}
            {mode === "sim" ? (
              <div className="flex items-center gap-1.5 border-l border-line pl-2">
                <button
                  type="button"
                  data-testid="btn-sim-portrait"
                  disabled={busyConnecting}
                  onClick={() => handleQuickSimConnect("sim:portrait")}
                  className="inline-flex h-9 items-center gap-1.5 rounded-lg border border-amber-300/80 bg-amber-50 px-2.5 text-[12px] font-medium text-amber-900 transition-colors hover:bg-amber-100 disabled:opacity-50"
                  title="一键连接竖屏模拟源 (1080×1920@60fps)"
                >
                  <Smartphone className="h-3.5 w-3.5" />
                  <span>sim:portrait</span>
                </button>
                <button
                  type="button"
                  data-testid="btn-sim-landscape"
                  disabled={busyConnecting}
                  onClick={() => handleQuickSimConnect("sim:landscape")}
                  className="inline-flex h-9 items-center gap-1.5 rounded-lg border border-amber-300/80 bg-amber-50 px-2.5 text-[12px] font-medium text-amber-900 transition-colors hover:bg-amber-100 disabled:opacity-50"
                  title="一键连接横屏模拟源 (1920×1080@60fps)"
                >
                  <Monitor className="h-3.5 w-3.5" />
                  <span>sim:landscape</span>
                </button>
              </div>
            ) : null}

            {/* Disk indicator even when idle (if hydrated) */}
            {diskFreeGb > 0 ? (
              <div
                className={cn(
                  "ml-auto hidden items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11.5px] font-medium tabular-nums lg:inline-flex",
                  diskWarning
                    ? "border-amber-300 bg-amber-50 text-amber-800"
                    : "border-line bg-surface-elevated text-ink-secondary"
                )}
              >
                <HardDrive className="h-3.5 w-3.5 shrink-0" />
                <span>可用 {diskFreeGb.toFixed(1)} GB</span>
              </div>
            ) : null}
          </form>
        ) : (
          <div
            className="flex flex-wrap items-center justify-between gap-2.5"
            data-testid="connected-bar"
          >
            {/* Room identity & stream summary */}
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <div className="flex min-w-0 items-center gap-2">
                <span
                  className={cn(
                    "h-2.5 w-2.5 shrink-0 rounded-full",
                    connectionState === "previewing"
                      ? "bg-emerald-500"
                      : "animate-pulse bg-amber-500"
                  )}
                />
                <h1 className="max-w-[260px] truncate text-[14px] font-semibold text-ink">
                  {roomTitle || roomId || "直播间"}
                </h1>
                {roomId ? (
                  <span className="rounded bg-surface-muted px-1.5 py-0.5 font-mono text-[11px] text-ink-secondary">
                    {platform === "sim" ? roomId : `ID ${roomId}`}
                  </span>
                ) : null}
              </div>

              {stream ? (
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="inline-flex items-center gap-1 rounded-md border border-line bg-surface-elevated px-2 py-0.5 font-mono text-[11.5px] font-medium tabular-nums text-ink-secondary">
                    {stream.orientation === "portrait" ? "竖屏" : "横屏"} ·{" "}
                    {stream.display_width}×{stream.display_height} · {formatFps(stream.fps)} ·{" "}
                    {(stream.video_codec || "—").toUpperCase()}
                    {stream.quality_label ? ` · ${stream.quality_label.toUpperCase()}` : ""}
                  </span>
                  <span className="hidden rounded-md border border-line bg-surface-elevated px-2 py-0.5 font-mono text-[11.5px] tabular-nums text-ink-secondary xl:inline-flex">
                    {formatBitrate(bitrateBps > 0 ? bitrateBps : stream.bitrate_bps)}
                  </span>
                </div>
              ) : null}
            </div>

            {/* Right status & actions */}
            <div className="flex shrink-0 items-center gap-2">
              <div
                data-testid="disk-status"
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[12px] font-medium tabular-nums",
                  diskWarning
                    ? "border-amber-300 bg-amber-50 text-amber-800"
                    : "border-line bg-surface-elevated text-ink-secondary"
                )}
                title={diskWarning ? "磁盘可用空间低于告警阈值，请及时清理" : "录制目录可用磁盘空间"}
              >
                {diskWarning ? (
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
                ) : (
                  <HardDrive className="h-3.5 w-3.5 shrink-0 text-ink-muted" />
                )}
                <span>剩余 {diskFreeGb.toFixed(1)} GB</span>
              </div>

              {mode === "sim" ? (
                <button
                  type="button"
                  data-testid="btn-sim-drop"
                  disabled={dropStreamMutation.isPending || connectionState === "reconnecting"}
                  onClick={() => dropStreamMutation.mutate()}
                  className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-amber-300 bg-amber-50 px-2.5 text-[12px] font-medium text-amber-900 transition-colors hover:bg-amber-100 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <WifiOff className="h-3.5 w-3.5" />
                  <span>{connectionState === "reconnecting" ? "断流重连中…" : "模拟断流"}</span>
                </button>
              ) : null}

              <button
                type="button"
                data-testid="btn-disconnect"
                disabled={disconnectMutation.isPending}
                onClick={() => disconnectMutation.mutate()}
                className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-line-strong bg-white px-3 text-[12px] font-medium text-ink transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:opacity-50"
              >
                {disconnectMutation.isPending ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Unplug className="h-3.5 w-3.5" />
                )}
                <span>断开连接</span>
              </button>
            </div>
          </div>
        )}
      </header>

      {/* Inline Action Error & Live WS Alert Strip */}
      {actionError || alerts.length > 0 ? (
        <div className="shrink-0 space-y-1.5 border-b border-line bg-surface-elevated px-4 py-2">
          {actionError ? (
            <div className="flex items-center justify-between gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-1.5 text-[12.5px] text-red-700">
              <div className="flex items-center gap-2">
                <AlertTriangle className="h-4 w-4 shrink-0" />
                <span>{actionError}</span>
              </div>
              <button
                type="button"
                onClick={() => setActionError(null)}
                className="rounded p-0.5 text-red-500 hover:bg-red-100"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          ) : null}

          {alerts.map((alert) => (
            <div
              key={alert.id}
              className={cn(
                "flex items-center justify-between gap-2 rounded-lg border px-3 py-1.5 text-[12.5px]",
                alert.level === "error"
                  ? "border-red-200 bg-red-50 text-red-700"
                  : alert.level === "warning"
                    ? "border-amber-200 bg-amber-50 text-amber-800"
                    : "border-sky-200 bg-sky-50 text-sky-800"
              )}
            >
              <div className="flex items-center gap-2">
                <AlertTriangle className="h-4 w-4 shrink-0" />
                <span>{alert.message}</span>
              </div>
              <button
                type="button"
                onClick={() => dismissAlert(alert.id)}
                className="rounded p-0.5 opacity-70 hover:opacity-100"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
        </div>
      ) : null}

      {/* Main Split Workspace: Left/Center Stage + Right Clip Drawer */}
      <div className="flex min-h-0 flex-1 overflow-hidden p-3.5 gap-3.5">
        {/* Left/Center: Adaptive Live Preview Stage + M2 Recording Control Deck */}
        <section className="flex min-h-0 min-w-0 flex-1 flex-col gap-3">
          <div className="min-h-0 flex-1">
            <AdaptiveLivePlayer />
          </div>

          {/* M2 Recording & Slicing Control Deck (clean preview-ready layout) */}
          <div
            data-testid="control-deck"
            className="shrink-0 rounded-xl border border-line bg-surface-panel p-3.5 shadow-sm"
          >
            <div className="flex flex-wrap items-center justify-between gap-3">
              {/* Recording status + current segment readout */}
              <div className="flex items-center gap-4">
                <div className="flex items-center gap-2">
                  <span
                    className={cn(
                      "inline-flex h-2.5 w-2.5 rounded-full",
                      recordState === "recording"
                        ? "animate-pulse bg-red-500"
                        : connectionState === "reconnecting"
                          ? "animate-pulse bg-amber-500"
                          : "bg-zinc-300"
                    )}
                  />
                  <div>
                    <div className="text-[11px] font-medium text-ink-muted">录制状态</div>
                    <div className="font-mono text-[14px] font-semibold tabular-nums text-ink">
                      {recordState === "recording"
                        ? `录制中 ${formatDurationMs(elapsedMs)}`
                        : connectionState === "reconnecting"
                          ? "断流重连中"
                          : "未录制"}
                    </div>
                  </div>
                </div>

                <div className="h-7 w-px bg-line" />

                <div>
                  <div className="text-[11px] font-medium text-ink-muted">当前待切片段</div>
                  <div className="font-mono text-[14px] font-semibold tabular-nums text-ink-secondary">
                    {formatDurationMs(currentSegmentMs)}
                  </div>
                </div>
              </div>

              {/* Primary M2 action cluster */}
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled
                  title="录制控制与母带落盘引擎将在 M2 阶段接入，当前支持无损原生画幅实时预览"
                  className="inline-flex h-9 cursor-not-allowed items-center gap-1.5 rounded-lg bg-zinc-900/90 px-3.5 text-[12.5px] font-medium text-white opacity-45"
                >
                  <Circle className="h-3.5 w-3.5 fill-current" />
                  <span>{recordState === "recording" ? "停止录制" : "开始录制"}</span>
                </button>

                <button
                  type="button"
                  disabled
                  title="开启录制后可一键异步切片（快捷键 C / Space）"
                  className="inline-flex h-9 cursor-not-allowed items-center gap-1.5 rounded-lg border border-line-strong bg-surface-elevated px-3.5 text-[12.5px] font-medium text-ink opacity-50"
                >
                  <Scissors className="h-3.5 w-3.5" />
                  <span>立即切片</span>
                  <kbd className="rounded border border-line bg-white px-1 py-0.5 font-mono text-[10px] text-ink-muted">
                    C
                  </kbd>
                </button>

                <button
                  type="button"
                  disabled
                  title="推进待切起点并跳过当前区间（快捷键 R）"
                  className="inline-flex h-9 cursor-not-allowed items-center gap-1.5 rounded-lg border border-line bg-surface-elevated px-3 text-[12.5px] font-medium text-ink-secondary opacity-50"
                >
                  <Flag className="h-3.5 w-3.5" />
                  <span>重置起点</span>
                  <kbd className="rounded border border-line bg-white px-1 py-0.5 font-mono text-[10px] text-ink-muted">
                    R
                  </kbd>
                </button>
              </div>
            </div>

            {/* Lightweight timeline strip */}
            <div className="mt-3 flex items-center gap-3">
              <div className="relative h-2 flex-1 overflow-hidden rounded-full bg-surface-muted">
                {elapsedMs > 0 ? (
                  <div
                    className="absolute inset-y-0 left-0 rounded-full bg-accent/40"
                    style={{ width: `${cursorPct}%` }}
                  />
                ) : null}
                {marks.map((m) => {
                  const leftPct = elapsedMs > 0 ? Math.min(100, (m.ts_ms / elapsedMs) * 100) : 0;
                  return (
                    <span
                      key={m.id}
                      style={{ left: `${leftPct}%` }}
                      className={cn(
                        "absolute top-0 h-full w-0.5",
                        m.kind === "cut" ? "bg-accent" : "bg-amber-500"
                      )}
                    />
                  );
                })}
              </div>
              <span className="shrink-0 text-[11px] text-ink-muted">
                {isConnected
                  ? "单流中继预览稳定运行中 · 切点时间轴已就绪"
                  : "M1 预览就绪，连接后进入原生画幅预览"}
              </span>
            </div>
          </div>
        </section>

        {/* Right Drawer: Real-time Clips Panel */}
        <aside
          data-testid="clip-drawer"
          className="flex w-[340px] shrink-0 flex-col overflow-hidden rounded-xl border border-line bg-surface-panel shadow-sm xl:w-[372px]"
        >
          <div className="flex h-[46px] shrink-0 items-center justify-between border-b border-line px-3.5">
            <div className="flex items-center gap-2">
              <Film className="h-4 w-4 text-ink-secondary" />
              <h2 className="text-[13px] font-semibold text-ink">本场已切 {clips.length} 段</h2>
            </div>
            <button
              type="button"
              disabled
              title="开录并产生场次目录后可在 Finder 中直接定位"
              className="inline-flex h-7 cursor-not-allowed items-center gap-1 rounded-md border border-line bg-surface-elevated px-2 text-[11.5px] font-medium text-ink-muted opacity-60"
            >
              <FolderOpen className="h-3.5 w-3.5" />
              <span>打开目录</span>
            </button>
          </div>

          <div className="flex-1 overflow-y-auto p-3">
            {clips.length > 0 ? (
              <div className="space-y-2">
                {clips.map((clip) => (
                  <ClipCard key={clip.id} clip={clip} />
                ))}
              </div>
            ) : (
              <div className="flex h-full flex-col items-center justify-center rounded-lg border border-dashed border-line bg-surface-elevated/60 px-5 py-8 text-center">
                <div className="mb-2.5 flex h-10 w-10 items-center justify-center rounded-xl bg-surface-muted text-ink-muted">
                  <Scissors className="h-5 w-5" />
                </div>
                <p className="text-[13px] font-medium text-ink">实时切片抽屉已就绪</p>
                <p className="mt-1.5 text-[12px] leading-relaxed text-ink-muted">
                  {isConnected
                    ? "当前处于原画实时监播态。后续开启录制并打点后，切片将以倒序卡片实时呈现在此处。"
                    : "M1 预览就绪，连接直播间后即可体验最高分辨率探测与原生横竖屏自适应预览。"}
                </p>
              </div>
            )}
          </div>
        </aside>
      </div>
    </div>
  );
}
