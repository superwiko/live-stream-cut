import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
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
  Square,
  Unplug,
  WifiOff,
  X,
} from "lucide-react";

import { ClipCard } from "@/components/clips/ClipCard";
import { AdaptiveLivePlayer } from "@/components/video/AdaptiveLivePlayer";
import { ClipPlayerModal } from "@/components/video/ClipPlayerModal";
import { api, ApiError } from "@/lib/api";
import {
  cn,
  formatBitrate,
  formatDurationMs,
  formatFps,
} from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";
import type { Clip, SavedRoom } from "@/types/api";

function isEditableElement(node: EventTarget | null): boolean {
  if (!(node instanceof HTMLElement)) return false;
  const tag = node.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
    return true;
  }
  if (node.isContentEditable) {
    return true;
  }
  return Boolean(node.closest("[contenteditable='true']"));
}

function isInteractiveButtonOrLink(node: EventTarget | null): boolean {
  if (!(node instanceof HTMLElement)) return false;
  const tag = node.tagName;
  if (tag === "BUTTON" || tag === "A") return true;
  return Boolean(node.closest("button, a, [role='button']"));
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
  const sessionId = useRecorderStore((s) => s.session_id);
  const elapsedMs = useRecorderStore((s) => s.elapsed_ms);
  const cursorMs = useRecorderStore((s) => s.cursor_ms);
  const currentSegmentMs = useRecorderStore((s) => s.current_segment_ms);
  const bitrateBps = useRecorderStore((s) => s.bitrate_bps);
  const diskFreeGb = useRecorderStore((s) => s.disk_free_gb);
  const diskWarning = useRecorderStore((s) => s.disk_warning);
  const marks = useRecorderStore((s) => s.marks);
  const gaps = useRecorderStore((s) => s.gaps);
  const clips = useRecorderStore((s) => s.clips);
  const alerts = useRecorderStore((s) => s.alerts);
  const dismissAlert = useRecorderStore((s) => s.dismissAlert);
  const applySnapshot = useRecorderStore((s) => s.applySnapshot);
  const applyMarkAdded = useRecorderStore((s) => s.applyMarkAdded);
  const upsertClipLocal = useRecorderStore((s) => s.upsertClipLocal);
  const removeClip = useRecorderStore((s) => s.removeClip);

  const [roomInput, setRoomInput] = useState("");
  const [selectedRoomId, setSelectedRoomId] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);
  const [playingClipId, setPlayingClipId] = useState<string | null>(null);

  const lastCutAtRef = useRef<number>(0);
  const cutInFlightRef = useRef<boolean>(false);
  const resetInFlightRef = useRef<boolean>(false);

  const isConnected = connectionState === "previewing" || connectionState === "reconnecting";
  const isConnecting = connectionState === "connecting";
  const isRecording = recordState === "recording";

  const playingClip = playingClipId ? clips.find((c) => c.id === playingClipId) ?? null : null;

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
      toast.success("直播间已连接，已锁定最高画质流");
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
      setPlayingClipId(null);
      applySnapshot(snapshot);
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      toast.info("已断开直播间连接");
    },
    onError: (err) => {
      setActionError(err instanceof ApiError ? err.detail : "断开连接失败");
    },
  });

  const startRecordMutation = useMutation({
    mutationFn: () => api.session.startRecord(),
    onMutate: () => {
      setActionError(null);
    },
    onSuccess: (res) => {
      setPlayingClipId(null);
      applySnapshot(res.snapshot);
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      toast.success("已开始无损录制，可按 C / Space 随时切片");
    },
    onError: (err) => {
      const msg = err instanceof ApiError ? err.detail : "开始录制失败";
      toast.error(msg);
      setActionError(msg);
    },
  });

  const stopRecordMutation = useMutation({
    mutationFn: () => api.session.stopRecord(),
    onMutate: () => {
      setActionError(null);
    },
    onSuccess: (res) => {
      applySnapshot(res.snapshot);
      if (res.tail_clip) {
        upsertClipLocal(res.tail_clip);
        toast.success(
          `已停止录制，已自动导出尾段 #${String(res.tail_clip.seq_no).padStart(3, "0")}`
        );
      } else {
        toast.info("已停止录制，本场切片已保留在右侧抽屉");
      }
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["session-detail", res.session_id] });
    },
    onError: (err) => {
      const msg = err instanceof ApiError ? err.detail : "停止录制失败";
      toast.error(msg);
      setActionError(msg);
    },
  });

  const cutMutation = useMutation({
    mutationFn: () => api.session.cut(),
    onSuccess: (clip) => {
      upsertClipLocal(clip);
      toast.success(
        `已切出 #${String(clip.seq_no).padStart(3, "0")}（${formatDurationMs(clip.duration_ms)}），后台导出中…`
      );
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
    },
    onError: (err) => {
      if (err instanceof ApiError && err.status === 400) {
        toast.warning(err.detail);
      } else {
        toast.error(err instanceof ApiError ? err.detail : "立即切片失败");
      }
    },
    onSettled: () => {
      cutInFlightRef.current = false;
    },
  });

  const resetCursorMutation = useMutation({
    mutationFn: () => api.session.resetCursor(),
    onSuccess: (res) => {
      applyMarkAdded({ mark: res.mark, cursor_ms: res.cursor_ms });
      toast.info(`已跳过当前段，起点推进至 ${formatDurationMs(res.cursor_ms)}`);
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "重置起点失败");
    },
    onSettled: () => {
      resetInFlightRef.current = false;
    },
  });

  const openDirMutation = useMutation({
    mutationFn: (sid: string) => api.sessions.openDir(sid),
    onSuccess: () => {
      toast.success("已在 Finder 中打开本场文件夹");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "打开本场文件夹失败");
    },
  });

  const dropStreamMutation = useMutation({
    mutationFn: () => api.sim.dropStream(5.0),
    onMutate: () => {
      setActionError(null);
    },
    onSuccess: () => {
      toast.warning("已触发 5 秒模拟断流，观察自动续录");
    },
    onError: (err) => {
      setActionError(err instanceof ApiError ? err.detail : "触发模拟断流失败");
    },
  });

  const triggerCut = useCallback(() => {
    const state = useRecorderStore.getState();
    if (state.record_state !== "recording") return;
    const now = Date.now();
    // Light debounce to prevent accidental hardware double-bounce without blocking rapid cuts
    if (cutInFlightRef.current || now - lastCutAtRef.current < 180) return;
    lastCutAtRef.current = now;
    cutInFlightRef.current = true;
    cutMutation.mutate();
  }, [cutMutation]);

  const triggerResetCursor = useCallback(() => {
    const state = useRecorderStore.getState();
    if (state.record_state !== "recording") return;
    if (resetInFlightRef.current) return;
    resetInFlightRef.current = true;
    resetCursorMutation.mutate();
  }, [resetCursorMutation]);

  // Global keyboard shortcuts (SPEC 6 #2):
  // Active ONLY when recording and ClipPlayerModal is NOT open.
  useEffect(() => {
    if (!isRecording || playingClipId !== null) return;

    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey || e.repeat || e.isComposing || e.keyCode === 229) {
        return;
      }
      if (isEditableElement(e.target) || isEditableElement(document.activeElement)) {
        return;
      }

      const key = e.key;
      const code = e.code;

      if (key === "c" || key === "C" || code === "KeyC") {
        e.preventDefault();
        triggerCut();
        return;
      }

      if (key === " " || code === "Space") {
        // Avoid hijacking Space when focus is explicitly on a button or link
        if (
          isInteractiveButtonOrLink(e.target) ||
          isInteractiveButtonOrLink(document.activeElement)
        ) {
          return;
        }
        e.preventDefault();
        triggerCut();
        return;
      }

      if (key === "r" || key === "R" || code === "KeyR") {
        e.preventDefault();
        triggerResetCursor();
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [isRecording, playingClipId, triggerCut, triggerResetCursor]);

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

  const handleQuickSavedRoomConnect = (room: SavedRoom) => {
    if (connectMutation.isPending || isConnecting) return;
    setRoomInput(room.room_ref);
    setSelectedRoomId(room.room_id);
    connectMutation.mutate(room.room_ref);
  };

  const handleToggleRecord = () => {
    if (startRecordMutation.isPending || stopRecordMutation.isPending) return;
    if (isRecording) {
      stopRecordMutation.mutate();
    } else {
      startRecordMutation.mutate();
    }
  };

  const handleRenameClip = async (clip: Clip, title: string) => {
    try {
      const updated = await api.clips.update(clip.id, { title, rename_file: true });
      upsertClipLocal(updated);
      void queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] });
      toast.success("已更新切片标题并同步重命名文件");
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "更新切片标题失败");
      throw err;
    }
  };

  const handleRetryClip = async (clip: Clip) => {
    try {
      const updated = await api.clips.retry(clip.id);
      upsertClipLocal(updated);
      toast.info(`已重新排队导出 #${String(clip.seq_no).padStart(3, "0")}`);
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "重试切片失败");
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

  const handleTranscribeClip = async (clip: Clip) => {
    try {
      const updated = await api.clips.transcribe(clip.id);
      upsertClipLocal(updated);
      void queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] });
      void queryClient.invalidateQueries({ queryKey: ["subtitles", "clip", clip.id] });
      toast.info(`已加入字幕识别队列 #${String(clip.seq_no).padStart(3, "0")}`);
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "触发切片字幕识别失败");
    }
  };

  const handleDeleteClip = async (clip: Clip) => {
    try {
      await api.clips.delete(clip.id);
      removeClip(clip.id);
      if (playingClipId === clip.id) {
        setPlayingClipId(null);
      }
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] });
      toast.success(`已删除切片 #${String(clip.seq_no).padStart(3, "0")}`);
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "删除切片失败");
    }
  };

  const busyConnecting = connectMutation.isPending || isConnecting;
  const busyRecordToggle = startRecordMutation.isPending || stopRecordMutation.isPending;
  const canStartRecord = connectionState === "previewing" && !isRecording && !busyRecordToggle;
  const canStopRecord = isRecording && !busyRecordToggle;

  const totalTimelineMs = Math.max(elapsedMs, cursorMs, ...marks.map((m) => m.ts_ms), 0);
  const toPct = (ms: number) =>
    totalTimelineMs > 0 ? Math.min(100, Math.max(0, (ms / totalTimelineMs) * 100)) : 0;
  const cursorPct = toPct(cursorMs);
  const pendingWidthPct =
    totalTimelineMs > 0 ? Math.max(0, Math.min(100 - cursorPct, toPct(elapsedMs) - cursorPct)) : 0;

  const streamResolution = stream ? `${stream.display_width}×${stream.display_height}` : undefined;
  const streamOrientation = stream?.orientation ?? "landscape";
  const quickRooms = (roomsQuery.data ?? []).slice(0, 6);

  return (
    <div className="flex h-full min-h-0 flex-col bg-surface-app">
      {/* Top Connection & Status Bar */}
      <header className="shrink-0 border-b border-line bg-surface-panel px-4 py-2.5">
        {!isConnected ? (
          <div className="space-y-2">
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

            {/* Quick one-click saved rooms pills */}
            {!isConnecting && quickRooms.length > 0 ? (
              <div
                data-testid="quick-rooms-bar"
                className="flex flex-wrap items-center gap-1.5"
              >
                <span className="text-[11.5px] font-medium text-ink-muted">常用一键直连：</span>
                {quickRooms.map((room) => (
                  <button
                    key={room.room_id}
                    type="button"
                    data-testid={`btn-quick-room-${room.room_id}`}
                    disabled={busyConnecting}
                    onClick={() => handleQuickSavedRoomConnect(room)}
                    title={`一键直连 ${room.name || room.room_id}（${room.room_ref}）`}
                    className="inline-flex h-6 max-w-[180px] items-center gap-1 rounded-full border border-line bg-surface-elevated px-2.5 text-[11.5px] font-medium text-ink-secondary transition-colors hover:border-zinc-400 hover:bg-white hover:text-ink disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    <PlugZap className="h-3 w-3 shrink-0 text-ink-muted" />
                    <span className="truncate">{room.name || room.room_id}</span>
                  </button>
                ))}
              </div>
            ) : null}
          </div>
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
      <div className="flex min-h-0 flex-1 gap-3.5 overflow-hidden p-3.5">
        {/* Left/Center: Adaptive Live Preview Stage + M2 Recording Control Deck */}
        <section className="flex min-h-0 min-w-0 flex-1 flex-col gap-3">
          <div className="min-h-0 flex-1">
            <AdaptiveLivePlayer />
          </div>

          {/* M2 Recording & Slicing Control Deck */}
          <div
            data-testid="control-deck"
            className="shrink-0 rounded-xl border border-line bg-surface-panel p-3.5 shadow-sm"
          >
            <div className="flex flex-wrap items-center justify-between gap-3">
              {/* Recording status + current segment readout */}
              <div className="flex items-center gap-4">
                <div className="flex items-center gap-2.5">
                  <span
                    className={cn(
                      "inline-flex h-2.5 w-2.5 rounded-full",
                      isRecording
                        ? "animate-pulse bg-red-500 ring-4 ring-red-500/20"
                        : connectionState === "reconnecting"
                          ? "animate-pulse bg-amber-500"
                          : "bg-zinc-300"
                    )}
                  />
                  <div>
                    <div className="text-[11px] font-medium text-ink-muted">录制状态</div>
                    <div
                      data-testid="record-status-text"
                      className={cn(
                        "font-mono text-[14px] font-semibold tabular-nums",
                        isRecording ? "text-red-600" : "text-ink"
                      )}
                    >
                      {isRecording
                        ? `● 录制中 ${formatDurationMs(elapsedMs)}`
                        : connectionState === "reconnecting"
                          ? "断流重连中"
                          : sessionId && elapsedMs > 0
                            ? `已停录 ${formatDurationMs(elapsedMs)}`
                            : "未录制"}
                    </div>
                  </div>
                </div>

                <div className="h-7 w-px bg-line" />

                <div>
                  <div className="text-[11px] font-medium text-ink-muted">当前待切</div>
                  <div
                    data-testid="current-segment-text"
                    className={cn(
                      "font-mono text-[14px] font-semibold tabular-nums",
                      isRecording ? "text-accent" : "text-ink-secondary"
                    )}
                  >
                    {formatDurationMs(isRecording ? currentSegmentMs : 0)}
                  </div>
                </div>
              </div>

              {/* Primary M2 action cluster */}
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  data-testid="btn-toggle-record"
                  disabled={isRecording ? !canStopRecord : !canStartRecord}
                  onClick={handleToggleRecord}
                  title={
                    isRecording
                      ? "停止当前录制（将按设置自动导出尾段切片）"
                      : isConnected
                        ? "开启无损母带录制（预览画面 0 中断）"
                        : "请先连接直播间后再开始录制"
                  }
                  className={cn(
                    "inline-flex h-9 items-center gap-1.5 rounded-lg px-3.5 text-[12.5px] font-medium shadow-sm transition-colors disabled:cursor-not-allowed disabled:opacity-45",
                    isRecording
                      ? "bg-red-600 text-white hover:bg-red-700"
                      : "bg-zinc-900 text-white hover:bg-zinc-800"
                  )}
                >
                  {busyRecordToggle ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : isRecording ? (
                    <Square className="h-3.5 w-3.5 fill-current" />
                  ) : (
                    <Circle className="h-3.5 w-3.5 fill-red-500 text-red-500" />
                  )}
                  <span>
                    {startRecordMutation.isPending
                      ? "正在开录…"
                      : stopRecordMutation.isPending
                        ? "正在停录…"
                        : isRecording
                          ? "停止录制"
                          : "开始录制"}
                  </span>
                </button>

                <button
                  type="button"
                  data-testid="btn-cut-clip"
                  disabled={!isRecording}
                  onClick={triggerCut}
                  title="立即切出 [当前起点, 此刻] 并推进起点（快捷键 C 或 Space）"
                  className={cn(
                    "inline-flex h-9 items-center gap-1.5 rounded-lg px-4 text-[12.5px] font-semibold transition-all disabled:cursor-not-allowed disabled:opacity-45",
                    isRecording
                      ? "bg-accent text-white shadow-sm hover:bg-accent-hover active:scale-[0.98]"
                      : "border border-line-strong bg-surface-elevated text-ink"
                  )}
                >
                  {cutMutation.isPending ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Scissors className="h-3.5 w-3.5" />
                  )}
                  <span>立即切片</span>
                  <kbd
                    className={cn(
                      "rounded border px-1 py-0.5 font-mono text-[10px] leading-none",
                      isRecording
                        ? "border-white/30 bg-white/15 text-white"
                        : "border-line bg-white text-ink-muted"
                    )}
                  >
                    C
                  </kbd>
                </button>

                <button
                  type="button"
                  data-testid="btn-reset-cursor"
                  disabled={!isRecording || resetCursorMutation.isPending}
                  onClick={triggerResetCursor}
                  title="跳过当前无关区间，直接推进待切起点（快捷键 R）"
                  className={cn(
                    "inline-flex h-9 items-center gap-1.5 rounded-lg border px-3 text-[12.5px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-45",
                    isRecording
                      ? "border-amber-300 bg-amber-50 text-amber-900 hover:bg-amber-100"
                      : "border-line bg-surface-elevated text-ink-secondary"
                  )}
                >
                  {resetCursorMutation.isPending ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Flag className="h-3.5 w-3.5" />
                  )}
                  <span>重置起点</span>
                  <kbd className="rounded border border-amber-300/70 bg-white/80 px-1 py-0.5 font-mono text-[10px] leading-none text-amber-800">
                    R
                  </kbd>
                </button>
              </div>
            </div>

            {/* Lightweight interactive timeline strip */}
            <div className="mt-3 space-y-1.5" data-testid="timeline-strip">
              <div className="flex items-center gap-2.5">
                <span className="shrink-0 font-mono text-[11px] tabular-nums text-ink-muted">
                  00:00:00
                </span>

                <div className="relative h-3 flex-1 rounded-full bg-surface-muted ring-1 ring-inset ring-line/70">
                  {/* Already-processed recorded range [0, cursor_ms] */}
                  {totalTimelineMs > 0 && cursorPct > 0 ? (
                    <div
                      className="absolute inset-y-0 left-0 rounded-l-full bg-zinc-400/35"
                      style={{ width: `${cursorPct}%` }}
                      title={`已推进至 ${formatDurationMs(cursorMs)}`}
                    />
                  ) : null}

                  {/* Active pending segment [cursor_ms, elapsed_ms] */}
                  {totalTimelineMs > 0 && pendingWidthPct > 0 ? (
                    <div
                      data-testid="timeline-pending-segment"
                      className={cn(
                        "absolute inset-y-0 rounded-r-full transition-[left,width] duration-300",
                        isRecording ? "bg-accent/75" : "bg-zinc-400/50"
                      )}
                      style={{
                        left: `${cursorPct}%`,
                        width: `${pendingWidthPct}%`,
                      }}
                      title={`当前待切区间 ${formatDurationMs(cursorMs)} → ${formatDurationMs(elapsedMs)}`}
                    />
                  ) : null}

                  {/* Gap intervals */}
                  {totalTimelineMs > 0
                    ? gaps.map((gap, idx) => {
                        const left = toPct(gap.start_ms);
                        const width = Math.max(0.8, toPct(gap.end_ms) - left);
                        return (
                          <div
                            key={`${gap.start_ms}-${gap.end_ms}-${idx}`}
                            data-testid="timeline-gap"
                            style={{ left: `${left}%`, width: `${Math.min(100 - left, width)}%` }}
                            title={`断流空档 ${formatDurationMs(gap.start_ms)} → ${formatDurationMs(gap.end_ms)}（${Math.max(1, Math.round(gap.duration_ms / 1000))} 秒）`}
                            className="absolute inset-y-0 bg-red-500/75"
                          />
                        );
                      })
                    : null}

                  {/* Cut & skip marks */}
                  {totalTimelineMs > 0
                    ? marks.map((m) => {
                        const leftPct = toPct(m.ts_ms);
                        const isCut = m.kind === "cut";
                        return (
                          <span
                            key={m.id}
                            data-testid={`timeline-mark-${m.kind}`}
                            style={{ left: `${leftPct}%` }}
                            title={
                              isCut
                                ? `切点 ${formatDurationMs(m.ts_ms)}`
                                : `跳过起点 ${formatDurationMs(m.ts_ms)}`
                            }
                            className="group/mark absolute top-1/2 z-10 -translate-x-1/2 -translate-y-1/2 cursor-default"
                          >
                            <span
                              className={cn(
                                "block h-3.5 w-1 rounded-full shadow-sm ring-1 ring-white",
                                isCut ? "bg-emerald-600" : "bg-amber-500"
                              )}
                            />
                          </span>
                        );
                      })
                    : null}

                  {/* Current cursor handle */}
                  {totalTimelineMs > 0 ? (
                    <span
                      style={{ left: `${cursorPct}%` }}
                      title={`当前待切起点 ${formatDurationMs(cursorMs)}`}
                      className="pointer-events-none absolute top-1/2 z-20 h-4 w-1 -translate-x-1/2 -translate-y-1/2 rounded-full bg-accent ring-2 ring-white"
                    />
                  ) : null}
                </div>

                <span className="shrink-0 font-mono text-[11px] tabular-nums text-ink-secondary">
                  {formatDurationMs(elapsedMs)}
                </span>
              </div>

              {/* Timeline legend & shortcut hints */}
              <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-ink-muted">
                <div className="flex flex-wrap items-center gap-3">
                  <span className="inline-flex items-center gap-1">
                    <span className="h-2 w-2 rounded-full bg-accent" />
                    待切段
                  </span>
                  <span className="inline-flex items-center gap-1">
                    <span className="h-2 w-2 rounded-full bg-emerald-600" />
                    切点 ({marks.filter((m) => m.kind === "cut").length})
                  </span>
                  <span className="inline-flex items-center gap-1">
                    <span className="h-2 w-2 rounded-full bg-amber-500" />
                    跳过 ({marks.filter((m) => m.kind === "skip").length})
                  </span>
                  {gaps.length > 0 ? (
                    <span className="inline-flex items-center gap-1 text-red-600">
                      <span className="h-2 w-2 rounded-full bg-red-500" />
                      断流 ({gaps.length})
                    </span>
                  ) : null}
                </div>

                <span>
                  {isRecording
                    ? "快捷键已启用：C / Space 立即切片 · R 重置起点（输入时自动屏蔽）"
                    : isConnected
                      ? "预览中点击「开始录制」无缝写入母带，画面 0 中断"
                      : "连接直播间后进入原生画幅预览与实时切片"}
                </span>
              </div>
            </div>
          </div>
        </section>

        {/* Right Drawer: Real-time Clips Panel (340px ~ 372px) */}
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
              data-testid="btn-open-session-dir"
              disabled={!sessionId || openDirMutation.isPending}
              onClick={() => {
                if (sessionId) openDirMutation.mutate(sessionId);
              }}
              title={
                sessionId
                  ? "在 macOS Finder 中打开本场录像与切片目录"
                  : "开始录制生成场次目录后可一键在 Finder 中打开"
              }
              className="inline-flex h-7 items-center gap-1 rounded-md border border-line bg-surface-elevated px-2 text-[11.5px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:bg-white hover:text-ink disabled:cursor-not-allowed disabled:opacity-50"
            >
              {openDirMutation.isPending ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <FolderOpen className="h-3.5 w-3.5" />
              )}
              <span>打开本场文件夹</span>
            </button>
          </div>

          <div className="flex-1 overflow-y-auto p-3">
            {clips.length > 0 ? (
              <div className="space-y-2.5">
                {clips.map((clip) => (
                  <ClipCard
                    key={clip.id}
                    clip={clip}
                    orientation={streamOrientation}
                    resolution={streamResolution}
                    onPlay={(c) => setPlayingClipId(c.id)}
                    onRename={handleRenameClip}
                    onRetry={handleRetryClip}
                    onReveal={handleRevealClip}
                    onDelete={handleDeleteClip}
                    onTranscribe={handleTranscribeClip}
                    onOpenSubtitles={(c) => setPlayingClipId(c.id)}
                  />
                ))}
              </div>
            ) : (
              <div className="flex h-full flex-col items-center justify-center rounded-lg border border-dashed border-line bg-surface-elevated/60 px-5 py-8 text-center">
                <div className="mb-2.5 flex h-10 w-10 items-center justify-center rounded-xl bg-surface-muted text-ink-muted">
                  <Scissors className="h-5 w-5" />
                </div>
                <p className="text-[13px] font-medium text-ink">
                  {isRecording ? "录制中，随时点击「立即切片」" : "实时切片抽屉已就绪"}
                </p>
                <p className="mt-1.5 text-[12px] leading-relaxed text-ink-muted">
                  {isRecording
                    ? "按 C 或 Space 立即异步切出 [起点, 此刻] 的无损 MP4，支持边录边回放与原地重命名。"
                    : isConnected
                      ? "点击左下角「开始录制」开启流式母带写入，切片将以倒序卡片实时呈现在此处。"
                      : "连接直播间并开启录制后，所有实时切片将在此处自动呈现。"}
                </p>
              </div>
            )}
          </div>
        </aside>
      </div>

      {/* Built-in Range video playback modal */}
      <ClipPlayerModal
        clip={playingClip}
        orientation={streamOrientation}
        resolution={streamResolution}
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
    </div>
  );
}
