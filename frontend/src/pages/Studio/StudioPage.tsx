import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type MouseEvent as ReactMouseEvent,
} from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Bookmark,
  Circle,
  Clock,
  Film,
  Flag,
  FolderOpen,
  HardDrive,
  Link2,
  Loader2,
  Minus,
  Monitor,
  PlugZap,
  Plus,
  Scissors,
  Smartphone,
  Square,
  Unplug,
  WifiOff,
  X,
} from "lucide-react";

import { ClipCard } from "@/components/clips/ClipCard";
import { RecutModal } from "@/components/clips/RecutModal";
import { AdaptiveLivePlayer } from "@/components/video/AdaptiveLivePlayer";
import { ClipPlayerModal } from "@/components/video/ClipPlayerModal";
import { useI18n, type I18nKey } from "@/i18n";
import { api, ApiError } from "@/lib/api";
import { cn, formatBitrate, formatDurationMs } from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";
import type { Clip, Mark, SavedRoom } from "@/types/api";

const QUALITY_LABEL_KEY_MAP: Record<string, I18nKey> = {
  ORIGIN: "quality.origin",
  FULL_HD1: "quality.fullHd1",
  HD1: "quality.hd1",
  SD1: "quality.sd1",
  SD2: "quality.sd2",
  SNIFFED: "quality.sniffed",
};

function formatResolutionTier(width: number, height: number): string | null {
  const shortEdge = Math.min(width, height);
  if (!Number.isFinite(shortEdge) || shortEdge <= 0) return null;
  return `${shortEdge}p`;
}

function formatFpsValue(fps: number): string | null {
  if (!Number.isFinite(fps) || fps <= 0) return null;
  const rounded = Math.round(fps);
  return Math.abs(fps - rounded) < 0.05 ? String(rounded) : fps.toFixed(1);
}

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

function extractAccountNickname(rawName: string, roomId: string): string {
  const trimmed = rawName.trim();
  if (!trimmed || trimmed === roomId) return "";
  const sepIdx = trimmed.indexOf(" - ");
  const candidate = sepIdx > 0 ? trimmed.slice(0, sepIdx).trim() : trimmed;
  return candidate === roomId ? "" : candidate;
}

export function StudioPage({ clipDrawerOpen = true }: { clipDrawerOpen?: boolean } = {}) {
  const { t } = useI18n();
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
  const removeMarkLocal = useRecorderStore((s) => s.removeMarkLocal);
  const upsertClipLocal = useRecorderStore((s) => s.upsertClipLocal);
  const removeClip = useRecorderStore((s) => s.removeClip);

  const [roomInput, setRoomInput] = useState("");
  const [recentDropdownOpen, setRecentDropdownOpen] = useState(false);
  const [highlightedRoomIdx, setHighlightedRoomIdx] = useState(-1);
  const [confirmDisconnectOpen, setConfirmDisconnectOpen] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [playingClipId, setPlayingClipId] = useState<string | null>(null);
  const [recuttingClipId, setRecuttingClipId] = useState<string | null>(null);
  const [timelineHoverPct, setTimelineHoverPct] = useState<number | null>(null);
  const [hoveredMarkId, setHoveredMarkId] = useState<string | null>(null);

  const addressBarWrapRef = useRef<HTMLDivElement | null>(null);
  const timelineTrackWrapRef = useRef<HTMLDivElement | null>(null);
  const lastCutAtRef = useRef<number>(0);
  const cutInFlightRef = useRef<boolean>(false);
  const resetInFlightRef = useRef<boolean>(false);
  const lastMarkAtRef = useRef<number>(0);
  const markInFlightRef = useRef<boolean>(false);

  const isConnected = connectionState === "previewing" || connectionState === "reconnecting";
  const isConnecting = connectionState === "connecting";
  const isRecording = recordState === "recording";

  useEffect(() => {
    if (!isRecording && confirmDisconnectOpen) {
      setConfirmDisconnectOpen(false);
    }
  }, [isRecording, confirmDisconnectOpen]);

  useEffect(() => {
    if (!recentDropdownOpen) return;
    const handlePointerDown = (e: MouseEvent) => {
      if (addressBarWrapRef.current && !addressBarWrapRef.current.contains(e.target as Node)) {
        setRecentDropdownOpen(false);
        setHighlightedRoomIdx(-1);
      }
    };
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setRecentDropdownOpen(false);
        setHighlightedRoomIdx(-1);
      }
    };
    window.addEventListener("mousedown", handlePointerDown);
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("mousedown", handlePointerDown);
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [recentDropdownOpen]);

  useEffect(() => {
    if (!confirmDisconnectOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setConfirmDisconnectOpen(false);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [confirmDisconnectOpen]);

  const playingClip = playingClipId ? clips.find((c) => c.id === playingClipId) ?? null : null;
  const recuttingClip = recuttingClipId
    ? clips.find((c) => c.id === recuttingClipId) ?? null
    : null;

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
      toast.success(t("studio.toast.connected"));
    },
    onError: (err) => {
      setActionError(err instanceof ApiError ? err.detail : t("studio.error.connectFailed"));
    },
  });

  const disconnectMutation = useMutation({
    mutationFn: () => api.session.disconnect(),
    onMutate: () => {
      setActionError(null);
      setConfirmDisconnectOpen(false);
    },
    onSuccess: (snapshot) => {
      setPlayingClipId(null);
      setRecuttingClipId(null);
      applySnapshot(snapshot);
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      toast.info(t("studio.toast.disconnected"));
    },
    onError: (err) => {
      setActionError(err instanceof ApiError ? err.detail : t("studio.error.disconnectFailed"));
    },
  });

  const startRecordMutation = useMutation({
    mutationFn: () => api.session.startRecord(),
    onMutate: () => {
      setActionError(null);
    },
    onSuccess: (res) => {
      setPlayingClipId(null);
      setRecuttingClipId(null);
      applySnapshot(res.snapshot);
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      toast.success(t("studio.toast.recordStarted"));
    },
    onError: (err) => {
      const msg = err instanceof ApiError ? err.detail : t("studio.error.startRecordFailed");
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
          t("studio.toast.recordStoppedWithTail", {
            seq: String(res.tail_clip.seq_no).padStart(3, "0"),
          })
        );
      } else {
        toast.info(t("studio.toast.recordStopped"));
      }
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["session-detail", res.session_id] });
    },
    onError: (err) => {
      const msg = err instanceof ApiError ? err.detail : t("studio.error.stopRecordFailed");
      toast.error(msg);
      setActionError(msg);
    },
  });

  const openStorageSettingsMutation = useMutation({
    mutationFn: () => api.settings.openStorageSettings(),
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("common.error.openStorageSettings"));
    },
  });

  const cutMutation = useMutation({
    mutationFn: () => api.session.cut(),
    onSuccess: (clip) => {
      upsertClipLocal(clip);
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
    },
    onError: (err) => {
      if (err instanceof ApiError && err.status === 400) {
        toast.warning(err.detail);
      } else {
        toast.error(err instanceof ApiError ? err.detail : t("studio.error.cutFailed"));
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
      toast.info(t("studio.toast.resetCursor", { time: formatDurationMs(res.cursor_ms) }));
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("studio.error.resetCursorFailed"));
    },
    onSettled: () => {
      resetInFlightRef.current = false;
    },
  });

  const addMarkMutation = useMutation({
    mutationFn: (opts?: { sessionId?: string | null; tsMs?: number }) => {
      const state = useRecorderStore.getState();
      if (opts?.tsMs !== undefined) {
        if (state.record_state === "recording") {
          return api.session.addMark(opts.tsMs);
        }
        if (opts.sessionId) {
          return api.sessions.addMark(opts.sessionId, opts.tsMs);
        }
        return api.session.addMark(opts.tsMs);
      }
      return api.session.addMark();
    },
    onSuccess: (mark) => {
      const state = useRecorderStore.getState();
      applyMarkAdded({ mark, cursor_ms: state.cursor_ms });
      if (state.session_id) {
        void queryClient.invalidateQueries({ queryKey: ["session-detail", state.session_id] });
      }
      toast.success(t("studio.toast.markAdded", { time: formatDurationMs(mark.ts_ms) }));
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("studio.error.addMarkFailed"));
    },
    onSettled: () => {
      markInFlightRef.current = false;
    },
  });

  const openDirMutation = useMutation({
    mutationFn: (sid: string) => api.sessions.openDir(sid),
    onSuccess: () => {
      toast.success(t("studio.toast.openedSessionDir"));
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("studio.error.openSessionDirFailed"));
    },
  });

  const dropStreamMutation = useMutation({
    mutationFn: () => api.sim.dropStream(5.0),
    onMutate: () => {
      setActionError(null);
    },
    onSuccess: () => {
      toast.warning(t("studio.toast.simDropTriggered"));
    },
    onError: (err) => {
      setActionError(err instanceof ApiError ? err.detail : t("studio.error.simDropFailed"));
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

  const triggerAddMark = useCallback(() => {
    const state = useRecorderStore.getState();
    if (state.record_state !== "recording") return;
    const now = Date.now();
    if (markInFlightRef.current || now - lastMarkAtRef.current < 180) return;
    lastMarkAtRef.current = now;
    markInFlightRef.current = true;
    addMarkMutation.mutate(undefined);
  }, [addMarkMutation]);

  const triggerAddMarkAt = useCallback(
    (tsMs: number) => {
      const state = useRecorderStore.getState();
      if (!state.session_id) return;
      const now = Date.now();
      if (markInFlightRef.current || now - lastMarkAtRef.current < 180) return;
      lastMarkAtRef.current = now;
      markInFlightRef.current = true;
      addMarkMutation.mutate({
        sessionId: state.session_id,
        tsMs: Math.max(0, Math.round(tsMs)),
      });
    },
    [addMarkMutation]
  );

  const handleDeleteManualMark = useCallback(
    async (mark: Mark) => {
      const sid = useRecorderStore.getState().session_id;
      if (!sid) return;
      try {
        await api.sessions.deleteMark(sid, mark.id);
        removeMarkLocal(mark.id);
        setHoveredMarkId((prev) => (prev === mark.id ? null : prev));
        void queryClient.invalidateQueries({ queryKey: ["session-detail", sid] });
        toast.info(t("studio.toast.markRemoved"));
      } catch (err) {
        toast.error(err instanceof ApiError ? err.detail : t("studio.error.removeMarkFailed"));
      }
    },
    [queryClient, removeMarkLocal, t]
  );

  // Global keyboard shortcuts (SPEC 6 #2):
  // Active ONLY when recording and modals are NOT open.
  useEffect(() => {
    if (
      !isRecording ||
      playingClipId !== null ||
      recuttingClipId !== null ||
      confirmDisconnectOpen
    ) {
      return;
    }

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

      if (key === "m" || key === "M" || code === "KeyM") {
        e.preventDefault();
        triggerAddMark();
        return;
      }

      if (key === "r" || key === "R" || code === "KeyR") {
        e.preventDefault();
        triggerResetCursor();
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [
    isRecording,
    playingClipId,
    recuttingClipId,
    confirmDisconnectOpen,
    triggerCut,
    triggerAddMark,
    triggerResetCursor,
  ]);

  const handleConnectSubmit = (e: FormEvent) => {
    e.preventDefault();
    const target = roomInput.trim();
    if (!target || connectMutation.isPending || isConnecting) return;
    setRecentDropdownOpen(false);
    setHighlightedRoomIdx(-1);
    connectMutation.mutate(target);
  };

  const handleQuickSimConnect = (ref: "sim:portrait" | "sim:landscape") => {
    if (connectMutation.isPending || isConnecting) return;
    setRecentDropdownOpen(false);
    setHighlightedRoomIdx(-1);
    setRoomInput(ref);
    connectMutation.mutate(ref);
  };

  const handleQuickSavedRoomConnect = (room: SavedRoom) => {
    if (connectMutation.isPending || isConnecting) return;
    setRecentDropdownOpen(false);
    setHighlightedRoomIdx(-1);
    setRoomInput(room.room_ref);
    connectMutation.mutate(room.room_ref);
  };

  const handleDisconnectClick = () => {
    if (disconnectMutation.isPending) return;
    if (isRecording) {
      setConfirmDisconnectOpen(true);
      return;
    }
    disconnectMutation.mutate();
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
      toast.success(t("clip.toast.renamed"));
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : t("clip.error.renameFailed"));
      throw err;
    }
  };

  const handleRetryClip = async (clip: Clip) => {
    try {
      const updated = await api.clips.retry(clip.id);
      upsertClipLocal(updated);
      toast.info(
        t("studio.toast.retryClip", { seq: String(clip.seq_no).padStart(3, "0") })
      );
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : t("clip.error.retryFailed"));
    }
  };

  const handleRevealClip = async (clip: Clip) => {
    try {
      await api.clips.reveal(clip.id);
      toast.success(t("studio.toast.revealClip"));
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : t("studio.error.revealClipFailed"));
    }
  };

  const handleTranscribeClip = async (clip: Clip) => {
    try {
      const updated = await api.clips.transcribe(clip.id);
      upsertClipLocal(updated);
      void queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] });
      void queryClient.invalidateQueries({ queryKey: ["subtitles", "clip", clip.id] });
      toast.info(
        t("studio.toast.transcribeClip", { seq: String(clip.seq_no).padStart(3, "0") })
      );
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : t("studio.error.transcribeClipFailed"));
    }
  };

  const handleDeleteClip = async (clip: Clip) => {
    try {
      await api.clips.delete(clip.id);
      removeClip(clip.id);
      if (playingClipId === clip.id) {
        setPlayingClipId(null);
      }
      if (recuttingClipId === clip.id) {
        setRecuttingClipId(null);
      }
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["session-detail", clip.session_id] });
      toast.success(t("clip.toast.deleted", { seq: String(clip.seq_no).padStart(3, "0") }));
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : t("clip.error.deleteFailed"));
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
  const manualMarks = marks.filter((m) => m.kind === "mark");
  const trackMarks = marks.filter((m) => m.kind !== "mark");
  const canInteractTimeline = Boolean(sessionId && totalTimelineMs > 0);
  const timelineHoverMs =
    timelineHoverPct !== null ? Math.round((timelineHoverPct / 100) * totalTimelineMs) : null;

  const handleTimelineMouseMove = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (!canInteractTimeline) return;
    const wrap = timelineTrackWrapRef.current;
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    if (rect.width <= 0) return;
    const pct = Math.min(100, Math.max(0, ((e.clientX - rect.left) / rect.width) * 100));
    setTimelineHoverPct(pct);
  };

  const handleTimelineClick = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (!canInteractTimeline || hoveredMarkId !== null) return;
    const wrap = timelineTrackWrapRef.current;
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    if (rect.width <= 0) return;
    const pct = Math.min(100, Math.max(0, ((e.clientX - rect.left) / rect.width) * 100));
    triggerAddMarkAt(Math.round((pct / 100) * totalTimelineMs));
  };

  const streamResolution = stream ? `${stream.display_width}×${stream.display_height}` : undefined;
  const streamOrientation = stream?.orientation ?? "landscape";
  const allRooms = useMemo(() => {
    const raw = roomsQuery.data ?? [];
    const seen = new Set<string>();
    const deduped: SavedRoom[] = [];
    for (const room of raw) {
      if (seen.has(room.room_id)) continue;
      seen.add(room.room_id);
      deduped.push(room);
    }
    return deduped;
  }, [roomsQuery.data]);
  const filteredRecentRooms = useMemo(() => {
    const q = roomInput.trim().toLowerCase();
    if (!q) return allRooms;
    const exactSelected = allRooms.some(
      (r) => r.room_ref.toLowerCase() === q || r.room_id.toLowerCase() === q
    );
    if (exactSelected) return allRooms;
    return allRooms.filter((r) => {
      const nickname = extractAccountNickname(r.name, r.room_id).toLowerCase();
      return (
        nickname.includes(q) ||
        r.room_id.toLowerCase().includes(q) ||
        r.room_ref.toLowerCase().includes(q)
      );
    });
  }, [allRooms, roomInput]);

  const showRecentDropdown =
    recentDropdownOpen && !busyConnecting && !isConnected && filteredRecentRooms.length > 0;

  const handleRoomInputKeyDown = (e: ReactKeyboardEvent<HTMLInputElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (e.key === "ArrowDown") {
      if (filteredRecentRooms.length === 0) return;
      e.preventDefault();
      if (!recentDropdownOpen) {
        setRecentDropdownOpen(true);
        setHighlightedRoomIdx(0);
      } else {
        setHighlightedRoomIdx((prev) => (prev + 1) % filteredRecentRooms.length);
      }
      return;
    }
    if (e.key === "ArrowUp") {
      if (!recentDropdownOpen || filteredRecentRooms.length === 0) return;
      e.preventDefault();
      setHighlightedRoomIdx((prev) =>
        prev <= 0 ? filteredRecentRooms.length - 1 : prev - 1
      );
      return;
    }
    if (e.key === "Escape" && recentDropdownOpen) {
      e.preventDefault();
      setRecentDropdownOpen(false);
      setHighlightedRoomIdx(-1);
      return;
    }
    if (
      e.key === "Enter" &&
      showRecentDropdown &&
      highlightedRoomIdx >= 0 &&
      highlightedRoomIdx < filteredRecentRooms.length
    ) {
      e.preventDefault();
      handleQuickSavedRoomConnect(filteredRecentRooms[highlightedRoomIdx]);
    }
  };

  const formatQualityLabel = (label: string | null | undefined): string | null => {
    if (!label) return null;
    const key = label.trim().toUpperCase();
    if (!key) return null;
    const i18nKey = QUALITY_LABEL_KEY_MAP[key];
    return i18nKey ? t(i18nKey) : label.trim();
  };

  const liveBitrate = bitrateBps > 0 ? bitrateBps : stream?.bitrate_bps ?? 0;
  const fpsVal = stream ? formatFpsValue(stream.fps) : null;
  const qualitySummary = stream
    ? [
        stream.orientation === "portrait" ? t("common.portrait") : t("common.landscape"),
        formatResolutionTier(stream.display_width, stream.display_height),
        fpsVal ? t("studio.fps", { fps: fpsVal }) : null,
        formatQualityLabel(stream.quality_label),
      ]
        .filter((part): part is string => Boolean(part))
        .join(" · ")
    : "";
  const qualityTooltip = stream
    ? [
        t("studio.qualityTooltip.resolution", {
          width: stream.display_width,
          height: stream.display_height,
        }),
        t("studio.qualityTooltip.codec", {
          codec: (stream.video_codec || t("common.unknown")).toUpperCase(),
        }),
        liveBitrate > 0
          ? t("studio.qualityTooltip.bitrate", { bitrate: formatBitrate(liveBitrate) })
          : null,
      ]
        .filter((part): part is string => Boolean(part))
        .join(" · ")
    : undefined;

  return (
    <div className="flex h-full min-h-0 overflow-hidden bg-surface-app">
      {/* Main Recording Column (Connection Bar + Live Preview + Control Deck) */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {/* Top Connection & Status Bar */}
        <header className="min-h-[56px] shrink-0 border-b border-line bg-surface-panel px-4 py-2.5">
        {!isConnected ? (
          <form
            onSubmit={handleConnectSubmit}
            className="flex flex-wrap items-center gap-2"
            data-testid="connect-bar"
          >
            {/* Room URL / ID input with Recent Rooms focus dropdown */}
            <div ref={addressBarWrapRef} className="relative min-w-[240px] flex-1">
              <Link2 className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-muted" />
              <input
                type="text"
                data-testid="input-room-ref"
                value={roomInput}
                onFocus={() => {
                  if (allRooms.length > 0) setRecentDropdownOpen(true);
                }}
                onClick={() => {
                  if (allRooms.length > 0) setRecentDropdownOpen(true);
                }}
                onChange={(e) => {
                  setRoomInput(e.target.value);
                  setHighlightedRoomIdx(-1);
                  if (allRooms.length > 0) setRecentDropdownOpen(true);
                }}
                onKeyDown={handleRoomInputKeyDown}
                disabled={busyConnecting}
                placeholder={
                  mode === "sim" ? t("studio.placeholder.sim") : t("studio.placeholder.real")
                }
                autoComplete="off"
                className="h-9 w-full rounded-lg border border-line bg-surface-elevated pl-8 pr-3 text-[13px] text-ink placeholder:text-ink-muted outline-none transition-colors hover:border-line-strong focus:border-accent focus:bg-white disabled:opacity-60"
              />

              {showRecentDropdown ? (
                <div
                  data-testid="recent-rooms-dropdown"
                  role="listbox"
                  className="absolute left-0 right-0 top-full z-30 mt-1.5 overflow-hidden rounded-xl border border-line bg-surface-panel shadow-xl"
                >
                  <div className="max-h-64 overflow-y-auto p-1">
                    {filteredRecentRooms.map((room, idx) => {
                      const active = idx === highlightedRoomIdx;
                      const accountName = extractAccountNickname(room.name, room.room_id);
                      return (
                        <button
                          key={room.room_id}
                          type="button"
                          role="option"
                          aria-selected={active}
                          data-testid={`btn-quick-room-${room.room_id}`}
                          disabled={busyConnecting}
                          onMouseDown={(e) => e.preventDefault()}
                          onMouseEnter={() => setHighlightedRoomIdx(idx)}
                          onClick={() => handleQuickSavedRoomConnect(room)}
                          title={t("studio.connectRoomTitle", { name: accountName || room.room_id })}
                          className={cn(
                            "flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left transition-colors disabled:opacity-50",
                            active
                              ? "bg-surface-muted text-ink"
                              : "text-ink-secondary hover:bg-surface-muted/70 hover:text-ink"
                          )}
                        >
                          <Clock className="h-3.5 w-3.5 shrink-0 text-ink-muted" />
                          <span className="shrink-0 rounded bg-surface-elevated px-1.5 py-0.5 font-mono text-[11.5px] tabular-nums text-ink-secondary ring-1 ring-inset ring-line">
                            {room.room_id}
                          </span>
                          {accountName ? (
                            <span className="min-w-0 truncate text-[12.5px] font-medium text-ink">
                              {accountName}
                            </span>
                          ) : null}
                        </button>
                      );
                    })}
                  </div>
                </div>
              ) : null}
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
                  <span>{t("studio.connecting")}</span>
                </>
              ) : (
                <>
                  <PlugZap className="h-3.5 w-3.5" />
                  <span>{t("studio.connect")}</span>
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
                  title={t("studio.simPortraitTitle")}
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
                  title={t("studio.simLandscapeTitle")}
                >
                  <Monitor className="h-3.5 w-3.5" />
                  <span>sim:landscape</span>
                </button>
              </div>
            ) : null}

            {/* Disk indicator even when idle (if hydrated) */}
            {diskFreeGb > 0 ? (
              <div className="ml-auto hidden items-center gap-1.5 lg:inline-flex">
                <div
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11.5px] font-medium tabular-nums",
                    diskWarning
                      ? "border-amber-300 bg-amber-50 text-amber-800"
                      : "border-line bg-surface-elevated text-ink-secondary"
                  )}
                  title={diskWarning ? t("studio.diskLowTitle") : t("studio.diskNormalTitle")}
                >
                  {diskWarning ? (
                    <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
                  ) : (
                    <HardDrive className="h-3.5 w-3.5 shrink-0 text-ink-muted" />
                  )}
                  <span>{t("common.diskFree", { gb: diskFreeGb.toFixed(1) })}</span>
                </div>
                {diskWarning ? (
                  <button
                    type="button"
                    data-testid="btn-studio-open-storage"
                    disabled={openStorageSettingsMutation.isPending}
                    onClick={() => openStorageSettingsMutation.mutate()}
                    className="inline-flex h-7 items-center rounded-lg border border-amber-300 bg-white px-2.5 text-[11.5px] font-medium text-amber-900 transition-colors hover:bg-amber-50 disabled:opacity-50"
                  >
                    {t("common.cleanUpStorage")}
                  </button>
                ) : null}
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
                  {roomTitle || roomId || t("studio.liveRoomFallback")}
                </h1>
                {roomId ? (
                  <span className="rounded bg-surface-muted px-1.5 py-0.5 font-mono text-[11px] text-ink-secondary">
                    {platform === "sim" ? roomId : `ID ${roomId}`}
                  </span>
                ) : null}
              </div>

              {stream && qualitySummary ? (
                <span
                  data-testid="stream-quality-summary"
                  title={qualityTooltip}
                  className="inline-flex items-center rounded-md border border-line bg-surface-elevated px-2 py-0.5 text-[11.5px] font-medium tabular-nums text-ink-secondary"
                >
                  {qualitySummary}
                </span>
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
                title={diskWarning ? t("studio.diskLowTitle") : t("studio.diskNormalTitle")}
              >
                {diskWarning ? (
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
                ) : (
                  <HardDrive className="h-3.5 w-3.5 shrink-0 text-ink-muted" />
                )}
                <span>{t("common.diskFree", { gb: diskFreeGb.toFixed(1) })}</span>
              </div>
              {diskWarning ? (
                <button
                  type="button"
                  data-testid="btn-studio-open-storage"
                  disabled={openStorageSettingsMutation.isPending}
                  onClick={() => openStorageSettingsMutation.mutate()}
                  className="inline-flex h-8 items-center rounded-lg border border-amber-300 bg-white px-2.5 text-[12px] font-medium text-amber-900 transition-colors hover:bg-amber-50 disabled:opacity-50"
                >
                  {t("common.cleanUpStorage")}
                </button>
              ) : null}

              {mode === "sim" ? (
                <button
                  type="button"
                  data-testid="btn-sim-drop"
                  disabled={dropStreamMutation.isPending || connectionState === "reconnecting"}
                  onClick={() => dropStreamMutation.mutate()}
                  className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-amber-300 bg-amber-50 px-2.5 text-[12px] font-medium text-amber-900 transition-colors hover:bg-amber-100 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <WifiOff className="h-3.5 w-3.5" />
                  <span>
                    {connectionState === "reconnecting"
                      ? t("studio.simDropReconnecting")
                      : t("studio.simDrop")}
                  </span>
                </button>
              ) : null}

              <button
                type="button"
                data-testid="btn-disconnect"
                disabled={disconnectMutation.isPending}
                onClick={handleDisconnectClick}
                className={cn(
                  "inline-flex h-8 items-center gap-1.5 rounded-lg border px-3 text-[12px] font-medium transition-colors disabled:opacity-50",
                  isRecording
                    ? "border-red-200 bg-red-50 text-red-700 hover:border-red-300 hover:bg-red-100"
                    : "border-line-strong bg-white text-ink hover:border-red-300 hover:bg-red-50 hover:text-red-700"
                )}
              >
                {disconnectMutation.isPending ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Unplug className="h-3.5 w-3.5" />
                )}
                <span>{isRecording ? t("studio.stopAndDisconnect") : t("studio.disconnect")}</span>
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

        {/* Adaptive Live Preview Stage + M2 Recording Control Deck */}
        <section className="flex min-h-0 min-w-0 flex-1 flex-col gap-3 overflow-hidden p-3.5">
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
                    <div className="text-[11px] font-medium text-ink-muted">
                      {t("studio.deck.recordStatus")}
                    </div>
                    <div
                      data-testid="record-status-text"
                      className={cn(
                        "font-mono text-[14px] font-semibold tabular-nums",
                        isRecording ? "text-red-600" : "text-ink"
                      )}
                    >
                      {isRecording
                        ? t("studio.deck.recording", { duration: formatDurationMs(elapsedMs) })
                        : connectionState === "reconnecting"
                          ? t("player.status.reconnecting")
                          : sessionId && elapsedMs > 0
                            ? t("studio.deck.stoppedWithDuration", {
                                duration: formatDurationMs(elapsedMs),
                              })
                            : t("studio.deck.idle")}
                    </div>
                  </div>
                </div>

                <div className="h-7 w-px bg-line" />

                <div>
                  <div className="text-[11px] font-medium text-ink-muted">
                    {t("studio.deck.currentSegment")}
                  </div>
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
                      ? t("studio.deck.stopTooltip")
                      : isConnected
                        ? t("studio.deck.startTooltip")
                        : t("studio.deck.connectFirstTooltip")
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
                      ? t("studio.deck.starting")
                      : stopRecordMutation.isPending
                        ? t("studio.deck.stopping")
                        : isRecording
                          ? t("studio.deck.stopRecord")
                          : t("studio.deck.startRecord")}
                  </span>
                </button>

                <button
                  type="button"
                  data-testid="btn-cut-clip"
                  disabled={!isRecording}
                  onClick={triggerCut}
                  title={t("studio.deck.cutTooltip")}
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
                  <span>{t("studio.deck.cut")}</span>
                  <kbd
                    className={cn(
                      "rounded border px-1.5 py-0.5 font-mono text-[10px] leading-none",
                      isRecording
                        ? "border-white/30 bg-white/15 text-white"
                        : "border-line bg-white text-ink-muted"
                    )}
                  >
                    {t("studio.deck.cutKbd")}
                  </kbd>
                </button>

                <button
                  type="button"
                  data-testid="btn-add-mark"
                  disabled={!isRecording || addMarkMutation.isPending}
                  onClick={triggerAddMark}
                  title={t("studio.deck.markTooltip")}
                  className={cn(
                    "inline-flex h-9 items-center gap-1.5 rounded-lg border px-3 text-[12.5px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-45",
                    isRecording
                      ? "border-indigo-300 bg-indigo-50 text-indigo-900 hover:bg-indigo-100 active:scale-[0.98]"
                      : "border-line bg-surface-elevated text-ink-secondary"
                  )}
                >
                  {addMarkMutation.isPending ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Bookmark className="h-3.5 w-3.5" />
                  )}
                  <span>{t("studio.deck.mark")}</span>
                  <kbd className="rounded border border-indigo-300/70 bg-white/80 px-1 py-0.5 font-mono text-[10px] leading-none text-indigo-800">
                    M
                  </kbd>
                </button>

                <button
                  type="button"
                  data-testid="btn-reset-cursor"
                  disabled={!isRecording || resetCursorMutation.isPending}
                  onClick={triggerResetCursor}
                  title={t("studio.deck.resetStartTooltip")}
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
                  <span>{t("studio.deck.resetStart")}</span>
                  <kbd className="rounded border border-amber-300/70 bg-white/80 px-1 py-0.5 font-mono text-[10px] leading-none text-amber-800">
                    R
                  </kbd>
                </button>
              </div>
            </div>

            {/* Lightweight interactive timeline strip with upper manual mark lane */}
            <div className="mt-2.5 space-y-1.5" data-testid="timeline-strip">
              <div className="flex items-end gap-2.5">
                <span className="shrink-0 font-mono text-[11px] leading-3 tabular-nums text-ink-muted">
                  00:00:00
                </span>

                <div
                  ref={timelineTrackWrapRef}
                  onMouseMove={handleTimelineMouseMove}
                  onMouseLeave={() => {
                    setTimelineHoverPct(null);
                    setHoveredMarkId(null);
                  }}
                  onClick={handleTimelineClick}
                  className={cn(
                    "relative flex-1 select-none",
                    canInteractTimeline && "cursor-crosshair"
                  )}
                >
                  {/* Upper Manual Mark Lane (aligned 1:1 horizontally with track bar below) */}
                  <div data-testid="timeline-mark-lane" className="relative mb-1 h-6">
                    {/* Hover '+' add mark button + vertical hairline */}
                    {canInteractTimeline &&
                    timelineHoverPct !== null &&
                    timelineHoverMs !== null &&
                    hoveredMarkId === null ? (
                      <>
                        <span
                          style={{ left: `${timelineHoverPct}%` }}
                          className="pointer-events-none absolute bottom-[-16px] top-3.5 z-10 w-px -translate-x-1/2 bg-indigo-400/75"
                        />
                        <button
                          type="button"
                          data-testid="timeline-hover-add-mark"
                          style={{
                            left: `clamp(34px, ${timelineHoverPct}%, calc(100% - 34px))`,
                          }}
                          title={t("studio.timeline.hoverAddMarkTitle", {
                            time: formatDurationMs(timelineHoverMs),
                          })}
                          aria-label={t("studio.timeline.hoverAddMarkTitle", {
                            time: formatDurationMs(timelineHoverMs),
                          })}
                          onClick={(e) => {
                            e.stopPropagation();
                            triggerAddMarkAt(timelineHoverMs);
                          }}
                          className="absolute bottom-0.5 z-20 inline-flex h-[18px] -translate-x-1/2 items-center gap-0.5 rounded-full bg-indigo-600 px-1.5 font-mono text-[10px] font-medium text-white shadow-sm ring-2 ring-white transition-transform hover:scale-105 hover:bg-indigo-700"
                        >
                          <Plus className="h-2.5 w-2.5 stroke-[3]" />
                          <span>{formatDurationMs(timelineHoverMs)}</span>
                        </button>
                      </>
                    ) : null}

                    {/* Manual marks above the track */}
                    {totalTimelineMs > 0
                      ? manualMarks.map((m) => {
                          const leftPct = toPct(m.ts_ms);
                          const isHovered = hoveredMarkId === m.id;
                          return (
                            <div
                              key={m.id}
                              data-testid="timeline-mark-mark"
                              data-mark-id={m.id}
                              style={{ left: `${leftPct}%` }}
                              className="absolute bottom-0 top-0 z-20 -translate-x-1/2"
                            >
                              <span
                                className={cn(
                                  "pointer-events-none absolute bottom-[-14px] left-1/2 top-4 w-[1.5px] -translate-x-1/2 transition-colors",
                                  isHovered ? "bg-red-400/85" : "bg-indigo-400/80"
                                )}
                              />
                              <button
                                type="button"
                                data-testid="btn-remove-mark"
                                data-mark-id={m.id}
                                onMouseEnter={() => setHoveredMarkId(m.id)}
                                onMouseLeave={() =>
                                  setHoveredMarkId((prev) => (prev === m.id ? null : prev))
                                }
                                onClick={(e) => {
                                  e.stopPropagation();
                                  void handleDeleteManualMark(m);
                                }}
                                title={t("studio.timeline.manualMarkRemoveTitle", {
                                  time: formatDurationMs(m.ts_ms),
                                })}
                                aria-label={t("studio.timeline.manualMarkRemoveTitle", {
                                  time: formatDurationMs(m.ts_ms),
                                })}
                                className={cn(
                                  "absolute bottom-0.5 left-1/2 flex h-[18px] w-[18px] -translate-x-1/2 items-center justify-center rounded-full shadow-sm ring-2 ring-white transition-all",
                                  isHovered
                                    ? "scale-110 bg-red-500 text-white"
                                    : "bg-indigo-500 text-white hover:bg-red-500"
                                )}
                              >
                                {isHovered ? (
                                  <Minus className="h-2.5 w-2.5 stroke-[3]" />
                                ) : (
                                  <Bookmark className="h-2.5 w-2.5 fill-current" />
                                )}
                              </button>
                            </div>
                          );
                        })
                      : null}
                  </div>

                  {/* Main Timeline Track Bar */}
                  <div className="relative h-3 rounded-full bg-surface-muted ring-1 ring-inset ring-line/70">
                    {/* Already-processed recorded range [0, cursor_ms] */}
                    {totalTimelineMs > 0 && cursorPct > 0 ? (
                      <div
                        className="absolute inset-y-0 left-0 rounded-l-full bg-zinc-400/35"
                        style={{ width: `${cursorPct}%` }}
                        title={t("studio.timeline.processedTo", {
                          time: formatDurationMs(cursorMs),
                        })}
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
                        title={t("studio.timeline.pendingRange", {
                          start: formatDurationMs(cursorMs),
                          end: formatDurationMs(elapsedMs),
                        })}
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
                              style={{
                                left: `${left}%`,
                                width: `${Math.min(100 - left, width)}%`,
                              }}
                              title={t("studio.timeline.gapTitle", {
                                start: formatDurationMs(gap.start_ms),
                                end: formatDurationMs(gap.end_ms),
                                sec: Math.max(1, Math.round(gap.duration_ms / 1000)),
                              })}
                              className="absolute inset-y-0 bg-red-500/75"
                            />
                          );
                        })
                      : null}

                    {/* Cut & skip marks on the track */}
                    {totalTimelineMs > 0
                      ? trackMarks.map((m) => {
                          const leftPct = toPct(m.ts_ms);
                          const isCut = m.kind === "cut";
                          return (
                            <span
                              key={m.id}
                              data-testid={`timeline-mark-${m.kind}`}
                              style={{ left: `${leftPct}%` }}
                              title={
                                isCut
                                  ? t("studio.timeline.cutMarkTitle", {
                                      time: formatDurationMs(m.ts_ms),
                                    })
                                  : t("studio.timeline.resetMarkTitle", {
                                      time: formatDurationMs(m.ts_ms),
                                    })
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
                        title={t("studio.timeline.cursorTitle", {
                          time: formatDurationMs(cursorMs),
                        })}
                        className="pointer-events-none absolute top-1/2 z-20 h-4 w-1 -translate-x-1/2 -translate-y-1/2 rounded-full bg-accent ring-2 ring-white"
                      />
                    ) : null}
                  </div>
                </div>

                <span className="shrink-0 font-mono text-[11px] leading-3 tabular-nums text-ink-secondary">
                  {formatDurationMs(elapsedMs)}
                </span>
              </div>

              {/* Timeline legend & shortcut hints */}
              <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-ink-muted">
                <div className="flex flex-wrap items-center gap-3">
                  <span className="inline-flex items-center gap-1">
                    <span className="h-2 w-2 rounded-full bg-accent" />
                    {t("studio.timeline.legendPending")}
                  </span>
                  <span className="inline-flex items-center gap-1">
                    <span className="h-2 w-2 rounded-full bg-emerald-600" />
                    {t("studio.timeline.legendCuts", {
                      count: marks.filter((m) => m.kind === "cut").length,
                    })}
                  </span>
                  <span className="inline-flex items-center gap-1">
                    <span className="h-2 w-2 rounded-full bg-indigo-500" />
                    {t("studio.timeline.legendMarks", {
                      count: manualMarks.length,
                    })}
                  </span>
                  <span className="inline-flex items-center gap-1">
                    <span className="h-2 w-2 rounded-full bg-amber-500" />
                    {t("studio.timeline.legendResets", {
                      count: marks.filter((m) => m.kind === "skip").length,
                    })}
                  </span>
                  {gaps.length > 0 ? (
                    <span className="inline-flex items-center gap-1 text-red-600">
                      <span className="h-2 w-2 rounded-full bg-red-500" />
                      {t("studio.timeline.legendGaps", { count: gaps.length })}
                    </span>
                  ) : null}
                </div>

                <span>
                  {isRecording
                    ? t("studio.timeline.hintRecording")
                    : isConnected
                      ? t("studio.timeline.hintConnected")
                      : t("studio.timeline.hintIdle")}
                </span>
              </div>
            </div>
          </div>
        </section>
      </div>

      {/* Full-Height Right Inspector Pane: Real-time Clips Panel (340px ~ 372px) */}
      {clipDrawerOpen ? (
        <aside
          data-testid="clip-drawer"
          className="flex h-full w-[340px] shrink-0 flex-col overflow-hidden border-l border-line bg-surface-panel xl:w-[372px]"
        >
          <div className="flex h-[56px] shrink-0 items-center justify-between border-b border-line px-4">
            <div className="flex items-center gap-2">
              <Film className="h-4 w-4 text-ink-secondary" />
              <h2 className="text-[13px] font-semibold text-ink">
                {clips.length === 1
                  ? t("studio.drawer.titleOne", { count: clips.length })
                  : t("studio.drawer.title", { count: clips.length })}
              </h2>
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
                  ? t("studio.drawer.openDirTitleReady")
                  : t("studio.drawer.openDirTitleDisabled")
              }
              className="inline-flex h-7 items-center gap-1 rounded-md border border-line bg-surface-elevated px-2 text-[11.5px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:bg-white hover:text-ink disabled:cursor-not-allowed disabled:opacity-50"
            >
              {openDirMutation.isPending ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <FolderOpen className="h-3.5 w-3.5" />
              )}
              <span>{t("studio.drawer.openDir")}</span>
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
                    onRecut={(c) => setRecuttingClipId(c.id)}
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
                <p className="text-[13px] font-medium text-ink">{t("studio.drawer.emptyTitle")}</p>
                <p className="mt-1.5 text-[12px] leading-relaxed text-ink-muted">
                  {isRecording
                    ? t("studio.drawer.emptyDescRecording")
                    : t("studio.drawer.emptyDescIdle")}
                </p>
              </div>
            )}
          </div>
        </aside>
      ) : null}

      {/* Confirm disconnect while recording modal */}
      {confirmDisconnectOpen ? (
        <div
          data-testid="confirm-disconnect-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="confirm-disconnect-title"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 backdrop-blur-[2px]"
          onClick={() => setConfirmDisconnectOpen(false)}
        >
          <div
            className="w-full max-w-sm rounded-2xl border border-line bg-surface-panel p-5 shadow-xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start gap-3">
              <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-red-50 text-red-600">
                <AlertTriangle className="h-5 w-5" />
              </div>
              <div className="min-w-0">
                <h2
                  id="confirm-disconnect-title"
                  className="text-[14.5px] font-semibold text-ink"
                >
                  {t("studio.confirmDisconnect.title")}
                </h2>
                <p className="mt-1.5 text-[12.5px] leading-relaxed text-ink-secondary">
                  {t("studio.confirmDisconnect.desc")}
                </p>
              </div>
            </div>

            <div className="mt-5 flex items-center justify-end gap-2">
              <button
                type="button"
                data-testid="btn-cancel-disconnect"
                autoFocus
                onClick={() => setConfirmDisconnectOpen(false)}
                className="inline-flex h-8 items-center rounded-lg border border-line-strong bg-white px-3.5 text-[12.5px] font-medium text-ink transition-colors hover:bg-surface-elevated"
              >
                {t("studio.confirmDisconnect.keepRecording")}
              </button>
              <button
                type="button"
                data-testid="btn-confirm-disconnect"
                disabled={disconnectMutation.isPending}
                onClick={() => disconnectMutation.mutate()}
                className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-red-600 px-3.5 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-red-700 disabled:opacity-50"
              >
                {disconnectMutation.isPending ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : null}
                <span>{t("studio.confirmDisconnect.confirm")}</span>
              </button>
            </div>
          </div>
        </div>
      ) : null}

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

      {/* Whole-track visual trim / recut modal */}
      <RecutModal
        clip={recuttingClip}
        sessionDurationMs={totalTimelineMs}
        orientation={streamOrientation}
        sessionMarks={marks}
        isRecording={isRecording}
        onClose={() => setRecuttingClipId(null)}
        onSuccess={(updatedClip) => {
          upsertClipLocal(updatedClip);
          void queryClient.invalidateQueries({ queryKey: ["sessions"] });
          void queryClient.invalidateQueries({
            queryKey: ["session-detail", updatedClip.session_id],
          });
        }}
        onMarksChanged={() => {
          if (sessionId) {
            void queryClient.invalidateQueries({ queryKey: ["session-detail", sessionId] });
          }
        }}
      />
    </div>
  );
}
