import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
  AlertCircle,
  Bookmark,
  Film,
  Loader2,
  Pause,
  Play,
  Plus,
  RotateCcw,
  Scissors,
  SlidersHorizontal,
  Sparkles,
  X,
} from "lucide-react";

import { TrackTrimTimeline } from "@/components/clips/TrackTrimTimeline";
import { useI18n } from "@/i18n";
import { api, ApiError } from "@/lib/api";
import {
  cn,
  formatDurationMs,
  formatShortDurationTenths,
  formatTimecodeTenths,
} from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";
import type {
  Clip,
  FilmstripThumb,
  Mark,
  Orientation,
  SessionPreviewInfo,
  SliceMode,
} from "@/types/api";

const EMPTY_MARKS: Mark[] = [];

function isInteractiveControl(node: EventTarget | null): boolean {
  if (!(node instanceof HTMLElement)) return false;
  const tag = node.tagName;
  if (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    tag === "BUTTON" ||
    tag === "A"
  ) {
    return true;
  }
  if (node.isContentEditable) return true;
  return Boolean(node.closest("button, a, input, textarea, select, [role='button'], [contenteditable='true']"));
}

function isTextEditable(node: EventTarget | null): boolean {
  if (!(node instanceof HTMLElement)) return false;
  const tag = node.tagName;
  if (tag === "TEXTAREA" || tag === "SELECT") return true;
  if (tag === "INPUT") {
    const input = node as HTMLInputElement;
    return input.type !== "checkbox" && input.type !== "range" && input.type !== "radio";
  }
  if (node.isContentEditable) return true;
  return Boolean(node.closest("[contenteditable='true']"));
}

function mergeMark(list: Mark[], next: Mark): Mark[] {
  const idx = list.findIndex((m) => m.id === next.id);
  const updated = idx === -1 ? [...list, next] : list.map((m, i) => (i === idx ? next : m));
  return updated.sort((a, b) => a.ts_ms - b.ts_ms);
}

export interface RecutModalProps {
  clip: Clip | null;
  sessionDurationMs: number;
  orientation?: Orientation;
  sessionMarks?: Mark[];
  isRecording?: boolean;
  onClose: () => void;
  onSuccess: (clip: Clip, createdNew: boolean) => Promise<void> | void;
  onMarksChanged?: () => void;
}

export function RecutModal({
  clip,
  sessionDurationMs,
  orientation: _orientation,
  sessionMarks = EMPTY_MARKS,
  isRecording = false,
  onClose,
  onSuccess,
  onMarksChanged,
}: RecutModalProps) {
  const { t } = useI18n();
  void _orientation;

  const [startMs, setStartMs] = useState(0);
  const [endMs, setEndMs] = useState(0);
  const [playheadMs, setPlayheadMs] = useState(0);
  const [debouncedFrameMs, setDebouncedFrameMs] = useState(0);
  const [mode, setMode] = useState<SliceMode>("copy");
  const [submittingAction, setSubmittingAction] = useState<"new" | "replace" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const submitting = submittingAction !== null;

  const [localMarks, setLocalMarks] = useState<Mark[]>(sessionMarks);
  const [addingMark, setAddingMark] = useState(false);

  const [previewInfo, setPreviewInfo] = useState<SessionPreviewInfo | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [videoLoadError, setVideoLoadError] = useState(false);
  const [frameLoadError, setFrameLoadError] = useState(false);
  const [fallbackThumbError, setFallbackThumbError] = useState(false);
  const [filmstrip, setFilmstrip] = useState<FilmstripThumb[]>([]);
  const [filmstripDurationMs, setFilmstripDurationMs] = useState(0);
  const [filmstripLoading, setFilmstripLoading] = useState(false);
  const [isPlaying, setIsPlaying] = useState(false);

  const videoRef = useRef<HTMLVideoElement | null>(null);
  const seekRafRef = useRef<number | null>(null);
  const pendingSeekMsRef = useRef<number | null>(null);
  const playRafRef = useRef<number | null>(null);
  const initialVideoSeekedRef = useRef(false);
  const addingMarkRef = useRef(false);
  const lastLiveFrameUpdateRef = useRef(0);
  const liveFilmstripRefreshingRef = useRef(false);
  const lastLiveFilmstripFetchAtRef = useRef(0);

  const startMsRef = useRef(startMs);
  const endMsRef = useRef(endMs);
  const playheadMsRef = useRef(playheadMs);
  const activeSessionKeyRef = useRef<string | null>(null);
  startMsRef.current = startMs;
  endMsRef.current = endMs;
  playheadMsRef.current = playheadMs;

  const clipId = clip?.id ?? null;
  const clipSessionId = clip?.session_id ?? null;
  activeSessionKeyRef.current = clipId && clipSessionId ? `${clipId}:${clipSessionId}` : null;
  const clipStartMs = clip?.start_ms ?? 0;
  const clipEndMs = clip?.end_ms ?? 0;
  const clipMode = clip?.mode ?? "copy";

  // Reset modal editing state when switching clip or opening
  useEffect(() => {
    if (!clipId || !clipSessionId) return;
    setStartMs(clipStartMs);
    setEndMs(clipEndMs);
    setPlayheadMs(clipStartMs);
    setDebouncedFrameMs(clipStartMs);
    setMode(clipMode);
    setError(null);
    setSubmittingAction(null);
    setIsPlaying(false);
    setVideoLoadError(false);
    setFrameLoadError(false);
    setFallbackThumbError(false);
    initialVideoSeekedRef.current = false;
  }, [clipId, clipSessionId, clipStartMs, clipEndMs, clipMode]);

  // Keep local marks synced with parent props (WS updates / React Query refetches)
  useEffect(() => {
    if (!clipId) return;
    setLocalMarks([...sessionMarks].sort((a, b) => a.ts_ms - b.ts_ms));
  }, [clipId, sessionMarks]);

  // Prepare session preview video & filmstrip in parallel on open
  useEffect(() => {
    if (!clipId || !clipSessionId) {
      setPreviewInfo(null);
      setFilmstrip([]);
      setFilmstripDurationMs(0);
      setPreviewLoading(false);
      setFilmstripLoading(false);
      return;
    }

    let cancelled = false;
    setPreviewLoading(true);
    setFilmstripLoading(true);
    setPreviewInfo(null);
    setFilmstrip([]);
    setFilmstripDurationMs(0);
    setVideoLoadError(false);

    void api.sessions
      .preparePreview(clipSessionId)
      .then((info) => {
        if (!cancelled) {
          setPreviewInfo(info);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setPreviewInfo(null);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setPreviewLoading(false);
        }
      });

    void api.sessions
      .getFilmstrip(clipSessionId, 18)
      .then((res) => {
        if (!cancelled) {
          setFilmstrip(res.thumbs ?? []);
          setFilmstripDurationMs(res.duration_ms ?? 0);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setFilmstrip([]);
          setFilmstripDurationMs(0);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setFilmstripLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [clipId, clipSessionId]);

  // Cancel pending RAFs on unmount
  useEffect(() => {
    return () => {
      if (seekRafRef.current !== null) {
        window.cancelAnimationFrame(seekRafRef.current);
      }
      if (playRafRef.current !== null) {
        window.cancelAnimationFrame(playRafRef.current);
      }
    };
  }, []);

  const hasVideo = Boolean(
    previewInfo?.has_preview_video && previewInfo.preview_video_url && !videoLoadError
  );
  const isLiveFrameMode = Boolean(
    !hasVideo &&
      !previewLoading &&
      (previewInfo?.preview_status === "recording_live" || isRecording)
  );

  // Throttle + trailing debounce (~140ms) for live-recording frame preview while dragging
  useEffect(() => {
    if (!isLiveFrameMode) return;
    const now = Date.now();
    const elapsed = now - lastLiveFrameUpdateRef.current;
    const delay = elapsed >= 140 ? 0 : 140 - elapsed;
    const timer = window.setTimeout(() => {
      lastLiveFrameUpdateRef.current = Date.now();
      setDebouncedFrameMs(playheadMs);
      setFrameLoadError(false);
    }, delay);
    return () => window.clearTimeout(timer);
  }, [isLiveFrameMode, playheadMs]);

  // Silently refresh filmstrip in background during live recording whenever >= 10s of new
  // footage has accumulated (throttled to at most once every 10s, zero flicker/viewport shift).
  useEffect(() => {
    const recordingLive = isRecording || previewInfo?.preview_status === "recording_live";
    if (!clipId || !clipSessionId || !recordingLive || filmstripLoading) return;
    if (liveFilmstripRefreshingRef.current) return;
    if (sessionDurationMs - filmstripDurationMs < 10_000) return;

    const now = Date.now();
    if (now - lastLiveFilmstripFetchAtRef.current < 10_000) return;

    const sessionKey = `${clipId}:${clipSessionId}`;
    liveFilmstripRefreshingRef.current = true;
    lastLiveFilmstripFetchAtRef.current = now;
    void api.sessions
      .getFilmstrip(clipSessionId, 18)
      .then((res) => {
        if (activeSessionKeyRef.current === sessionKey && res.thumbs && res.thumbs.length > 0) {
          setFilmstrip(res.thumbs);
          setFilmstripDurationMs(res.duration_ms ?? 0);
        }
      })
      .catch(() => {
        // Ignore silent background refresh errors
      })
      .finally(() => {
        liveFilmstripRefreshingRef.current = false;
      });
  }, [
    clipId,
    clipSessionId,
    isRecording,
    previewInfo?.preview_status,
    filmstripLoading,
    sessionDurationMs,
    filmstripDurationMs,
  ]);

  const seekVideoRaf = useCallback((targetMs: number) => {
    pendingSeekMsRef.current = Math.max(0, targetMs);
    if (seekRafRef.current !== null) return;
    seekRafRef.current = window.requestAnimationFrame(() => {
      seekRafRef.current = null;
      const video = videoRef.current;
      const nextMs = pendingSeekMsRef.current;
      if (!video || nextMs === null) return;
      if (video.readyState >= 1) {
        const targetSec = nextMs / 1000;
        const clampedSec = Number.isFinite(video.duration)
          ? Math.min(video.duration, Math.max(0, targetSec))
          : Math.max(0, targetSec);
        video.currentTime = clampedSec;
      }
    });
  }, []);

  const pauseVideoIfPlaying = useCallback(() => {
    const video = videoRef.current;
    if (video && !video.paused) {
      video.pause();
    }
    setIsPlaying(false);
  }, []);

  const togglePlayPause = useCallback(() => {
    if (!hasVideo) return;
    const video = videoRef.current;
    if (!video) return;

    if (!video.paused) {
      video.pause();
      setIsPlaying(false);
      return;
    }

    const curStart = startMsRef.current;
    const curEnd = endMsRef.current;
    const curPlayhead = playheadMsRef.current;
    if (curPlayhead < curStart || curPlayhead >= curEnd - 50) {
      video.currentTime = curStart / 1000;
      setPlayheadMs(curStart);
    }

    void video.play().then(
      () => setIsPlaying(true),
      () => setIsPlaying(false)
    );
  }, [hasVideo]);

  // Silky 60fps playhead tracking & automatic pause at endMs while playing
  useEffect(() => {
    if (!isPlaying || !hasVideo) {
      if (playRafRef.current !== null) {
        window.cancelAnimationFrame(playRafRef.current);
        playRafRef.current = null;
      }
      return;
    }

    const tick = () => {
      const video = videoRef.current;
      if (!video || video.paused) {
        setIsPlaying(false);
        playRafRef.current = null;
        return;
      }
      const currentMs = Math.round(video.currentTime * 1000);
      const curEnd = endMsRef.current;
      if (currentMs >= curEnd) {
        video.pause();
        video.currentTime = curEnd / 1000;
        setPlayheadMs(curEnd);
        setIsPlaying(false);
        playRafRef.current = null;
        return;
      }
      setPlayheadMs(currentMs);
      playRafRef.current = window.requestAnimationFrame(tick);
    };

    playRafRef.current = window.requestAnimationFrame(tick);
    return () => {
      if (playRafRef.current !== null) {
        window.cancelAnimationFrame(playRafRef.current);
        playRafRef.current = null;
      }
    };
  }, [isPlaying, hasVideo]);

  const handleAddMarkAt = useCallback(
    async (tsMs: number) => {
      if (!clipSessionId || addingMarkRef.current) return;
      addingMarkRef.current = true;
      setAddingMark(true);
      try {
        const created = await api.sessions.addMark(clipSessionId, Math.round(tsMs));
        setLocalMarks((prev) => mergeMark(prev, created));
        const store = useRecorderStore.getState();
        if (store.session_id === clipSessionId) {
          store.upsertMarkLocal(created);
        }
        onMarksChanged?.();
        toast.success(t("studio.toast.markAdded", { time: formatDurationMs(created.ts_ms) }));
      } catch (err) {
        toast.error(err instanceof ApiError ? err.detail : t("studio.error.addMarkFailed"));
      } finally {
        addingMarkRef.current = false;
        setAddingMark(false);
      }
    },
    [clipSessionId, onMarksChanged, t]
  );

  const handleDeleteMark = useCallback(
    async (mark: Mark) => {
      if (!clipSessionId) return;
      try {
        await api.sessions.deleteMark(clipSessionId, mark.id);
        setLocalMarks((prev) => prev.filter((m) => m.id !== mark.id));
        const store = useRecorderStore.getState();
        if (store.session_id === clipSessionId) {
          store.removeMarkLocal(mark.id);
        }
        onMarksChanged?.();
        toast.info(t("studio.toast.markRemoved"));
      } catch (err) {
        toast.error(err instanceof ApiError ? err.detail : t("studio.error.removeMarkFailed"));
      }
    },
    [clipSessionId, onMarksChanged, t]
  );

  // Modal keyboard shortcuts: Escape closes, Space toggles Play/Pause, M adds manual mark at playhead
  useEffect(() => {
    if (!clipId) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape" && !submitting) {
        e.preventDefault();
        e.stopPropagation();
        onClose();
        return;
      }

      if (e.metaKey || e.ctrlKey || e.altKey || e.repeat) return;

      if (e.key === " " || e.code === "Space") {
        if (isInteractiveControl(e.target) || isInteractiveControl(document.activeElement)) {
          return;
        }
        e.preventDefault();
        e.stopPropagation();
        togglePlayPause();
        return;
      }

      if (e.key === "m" || e.key === "M" || e.code === "KeyM") {
        if (isTextEditable(e.target) || isTextEditable(document.activeElement)) {
          return;
        }
        e.preventDefault();
        e.stopPropagation();
        void handleAddMarkAt(playheadMsRef.current);
      }
    };
    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [clipId, submitting, onClose, togglePlayPause, handleAddMarkAt]);

  if (!clip) return null;

  const totalDurationMs = Math.max(
    previewInfo?.duration_ms ?? 0,
    sessionDurationMs,
    clip.end_ms,
    1000
  );
  const nextDurationMs = endMs - startMs;
  const durationValid = nextDurationMs >= 1000;
  const displayTitle = clip.title || clip.file_name;
  const seqText = String(clip.seq_no).padStart(3, "0");

  const handleVideoLoadedMetadata = () => {
    const video = videoRef.current;
    if (!video || initialVideoSeekedRef.current) return;
    initialVideoSeekedRef.current = true;
    const targetSec = playheadMsRef.current / 1000;
    if (Number.isFinite(video.duration)) {
      video.currentTime = Math.min(video.duration, Math.max(0, targetSec));
    } else {
      video.currentTime = Math.max(0, targetSec);
    }
  };

  const handleChangeRange = (
    nextStartMs: number,
    nextEndMs: number,
    _activeHandle: "start" | "end"
  ) => {
    void _activeHandle;
    setStartMs(nextStartMs);
    setEndMs(nextEndMs);
    setError(null);
  };

  const handleSeek = (nextPlayheadMs: number) => {
    setPlayheadMs(nextPlayheadMs);
    if (hasVideo) {
      seekVideoRaf(nextPlayheadMs);
    }
  };

  const handleDragEnd = (finalMs: number) => {
    if (isLiveFrameMode) {
      setDebouncedFrameMs(finalMs);
      setFrameLoadError(false);
    }
  };

  const submitRecut = async (createNew: boolean) => {
    if (submitting) return;
    if (endMs - startMs < 1000) {
      setError(t("recut.minDurationError"));
      return;
    }

    pauseVideoIfPlaying();
    setSubmittingAction(createNew ? "new" : "replace");
    setError(null);
    try {
      const result = await api.clips.recut(clip.id, {
        start_ms: Math.round(startMs),
        end_ms: Math.round(endMs),
        mode,
        create_new: createNew,
      });
      await onSuccess(result, createNew);
      const seq = String(result.seq_no).padStart(3, "0");
      toast.success(
        createNew ? t("recut.toast.savedNew", { seq }) : t("recut.toast.replacing", { seq })
      );
      onClose();
    } catch (err) {
      const msg = err instanceof ApiError ? err.detail : t("recut.error.failed");
      setError(msg);
      toast.error(msg);
    } finally {
      setSubmittingAction(null);
    }
  };

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    void submitRecut(true);
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={t("recut.ariaLabel", { title: displayTitle })}
      data-testid="recut-modal"
      onClick={() => {
        if (!submitting) onClose();
      }}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-sm"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[92vh] w-full max-w-4xl flex-col overflow-hidden rounded-2xl border border-line bg-surface-panel shadow-2xl"
      >
        {/* Header */}
        <div className="flex shrink-0 items-center justify-between gap-3 border-b border-line px-5 py-3">
          <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-0.5">
            <div className="flex items-center gap-2">
              <SlidersHorizontal className="h-4 w-4 shrink-0 text-accent" />
              <h3 className="text-[14.5px] font-semibold text-ink">
                {t("recut.title", { seq: seqText })}
              </h3>
            </div>
            <span
              className="max-w-[260px] truncate text-[12px] text-ink-secondary sm:max-w-[340px]"
              title={displayTitle}
            >
              {displayTitle}
            </span>
            <span className="hidden rounded-md border border-line bg-surface-elevated px-2 py-0.5 font-mono text-[11px] tabular-nums text-ink-muted md:inline-flex">
              {t("recut.originalRange", {
                start: formatDurationMs(clip.start_ms),
                end: formatDurationMs(clip.end_ms),
              })}
            </span>
          </div>
          <button
            type="button"
            disabled={submitting}
            onClick={onClose}
            aria-label={t("recut.closeAria")}
            className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-ink-muted transition-colors hover:bg-surface-muted hover:text-ink disabled:opacity-40"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <form
          onSubmit={handleSubmit}
          className="flex min-h-0 flex-1 flex-col overflow-hidden"
        >
          {/* Scrollable Editor Body */}
          <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-5 py-3.5">
            {/* A. Adaptive Video Preview Stage */}
            <div className="space-y-2">
              <div
                data-testid="recut-preview-stage"
                className="relative flex h-[250px] w-full items-center justify-center overflow-hidden rounded-xl bg-zinc-950 ring-1 ring-inset ring-black/20 sm:h-[310px]"
              >
                {hasVideo && previewInfo?.preview_video_url ? (
                  <>
                    <video
                      ref={videoRef}
                      data-testid="recut-preview-video"
                      src={previewInfo.preview_video_url}
                      preload="auto"
                      playsInline
                      onClick={togglePlayPause}
                      onLoadedMetadata={handleVideoLoadedMetadata}
                      onPlay={() => setIsPlaying(true)}
                      onPause={() => setIsPlaying(false)}
                      onEnded={() => setIsPlaying(false)}
                      onError={() => setVideoLoadError(true)}
                      className="max-h-full max-w-full cursor-pointer object-contain"
                    />
                    {!isPlaying ? (
                      <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
                        <span className="flex h-11 w-11 items-center justify-center rounded-full bg-black/55 text-white shadow-lg backdrop-blur-sm ring-1 ring-white/20">
                          <Play className="ml-0.5 h-5 w-5 fill-current" />
                        </span>
                      </div>
                    ) : null}
                  </>
                ) : isLiveFrameMode ? (
                  <>
                    {!frameLoadError ? (
                      <img
                        data-testid="recut-preview-frame"
                        src={api.sessions.previewFrameUrl(clip.session_id, debouncedFrameMs)}
                        alt={displayTitle}
                        onError={() => setFrameLoadError(true)}
                        className="max-h-full max-w-full object-contain"
                      />
                    ) : clip.thumb_name && !fallbackThumbError ? (
                      <img
                        src={api.clips.thumbUrl(clip.id, clip.updated_at)}
                        alt={displayTitle}
                        onError={() => setFallbackThumbError(true)}
                        className="max-h-full max-w-full object-contain opacity-80"
                      />
                    ) : (
                      <Film className="h-9 w-9 text-zinc-600" />
                    )}
                    <div
                      data-testid="recut-live-frame-badge"
                      className="absolute left-3 top-3 inline-flex items-center gap-1.5 rounded-full bg-black/65 px-2.5 py-1 text-[11px] font-medium text-white/95 backdrop-blur-sm ring-1 ring-white/15"
                    >
                      <span className="h-2 w-2 animate-pulse rounded-full bg-red-500" />
                      <span>{t("recut.liveFramePreview")}</span>
                    </div>
                  </>
                ) : previewLoading ? (
                  <div className="flex flex-col items-center gap-2 text-zinc-400">
                    <Loader2 className="h-5 w-5 animate-spin" />
                    <span className="text-[12px]">{t("recut.loadingPreview")}</span>
                  </div>
                ) : (
                  <div className="relative flex h-full w-full items-center justify-center">
                    {clip.thumb_name && !fallbackThumbError ? (
                      <img
                        src={api.clips.thumbUrl(clip.id, clip.updated_at)}
                        alt={displayTitle}
                        onError={() => setFallbackThumbError(true)}
                        className="max-h-full max-w-full object-contain opacity-70"
                      />
                    ) : (
                      <Film className="h-9 w-9 text-zinc-600" />
                    )}
                    <div className="absolute bottom-3 rounded-full bg-black/70 px-3 py-1 text-[11.5px] text-zinc-300 backdrop-blur-sm">
                      {t("recut.previewUnavailable")}
                    </div>
                  </div>
                )}
              </div>

              {/* Compact Transport & Selected Range Strip */}
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-line bg-surface-elevated px-3 py-1.5">
                <div className="flex flex-wrap items-center gap-2">
                  {hasVideo ? (
                    <button
                      type="button"
                      data-testid="recut-btn-play-pause"
                      onClick={togglePlayPause}
                      title={isPlaying ? t("recut.pause") : t("recut.play")}
                      aria-label={isPlaying ? t("recut.pause") : t("recut.play")}
                      className="inline-flex h-7 w-7 items-center justify-center rounded-lg bg-zinc-900 text-white shadow-sm transition-colors hover:bg-zinc-800"
                    >
                      {isPlaying ? (
                        <Pause className="h-3.5 w-3.5 fill-current" />
                      ) : (
                        <Play className="ml-0.5 h-3.5 w-3.5 fill-current" />
                      )}
                    </button>
                  ) : null}

                  <div
                    data-testid="recut-playhead-timecode"
                    className="font-mono text-[12px] font-medium tabular-nums text-ink"
                  >
                    <span>{formatTimecodeTenths(playheadMs)}</span>
                    <span className="mx-1 text-ink-muted">/</span>
                    <span className="text-ink-muted">{formatTimecodeTenths(totalDurationMs)}</span>
                  </div>

                  <button
                    type="button"
                    data-testid="recut-btn-add-mark"
                    disabled={addingMark}
                    onClick={() => void handleAddMarkAt(playheadMs)}
                    title={t("recut.addMarkTooltip")}
                    className="inline-flex h-7 items-center gap-1 rounded-lg border border-indigo-200 bg-indigo-50 px-2.5 text-[11.5px] font-medium text-indigo-800 transition-colors hover:bg-indigo-100 disabled:opacity-50"
                  >
                    {addingMark ? (
                      <Loader2 className="h-3 w-3 animate-spin" />
                    ) : (
                      <Plus className="h-3 w-3" />
                    )}
                    <Bookmark className="h-3 w-3" />
                    <span>{t("recut.addMark")}</span>
                    <kbd className="rounded border border-indigo-300/70 bg-white/85 px-1 py-0.5 font-mono text-[9.5px] leading-none text-indigo-700">
                      M
                    </kbd>
                  </button>
                </div>

                <div
                  data-testid="recut-duration"
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 font-mono text-[11.5px] tabular-nums",
                    durationValid
                      ? "border-line bg-white text-ink-secondary"
                      : "border-red-200 bg-red-50 font-medium text-red-700"
                  )}
                >
                  {durationValid ? (
                    <>
                      <span>
                        {formatTimecodeTenths(startMs)} → {formatTimecodeTenths(endMs)}
                      </span>
                      <span className="text-ink-muted">·</span>
                      <span className="font-semibold text-ink">
                        {formatShortDurationTenths(nextDurationMs)}
                      </span>
                    </>
                  ) : (
                    <span>{t("recut.minDurationError")}</span>
                  )}
                </div>
              </div>
            </div>

            {/* B. Whole-Track iPhone-Style Trim Timeline */}
            <TrackTrimTimeline
              key={clip.id}
              totalMs={totalDurationMs}
              startMs={startMs}
              endMs={endMs}
              playheadMs={playheadMs}
              marks={localMarks}
              thumbs={filmstrip}
              filmstripDurationMs={filmstripDurationMs}
              filmstripLoading={filmstripLoading}
              isRecording={isRecording || previewInfo?.preview_status === "recording_live"}
              minDurationMs={1000}
              onChangeRange={handleChangeRange}
              onSeek={handleSeek}
              onAddMark={handleAddMarkAt}
              onDeleteMark={handleDeleteMark}
              onDragStart={pauseVideoIfPlaying}
              onDragEnd={handleDragEnd}
            />

            {/* C. Compact Export Controls */}
            <div className="space-y-2.5">
              <div>
                <span className="block text-[12px] font-medium text-ink">
                  {t("recut.modeLabel")}
                </span>
                <div className="mt-1.5 grid grid-cols-2 gap-2">
                  <button
                    type="button"
                    data-testid="btn-recut-mode-copy"
                    onClick={() => setMode("copy")}
                    className={cn(
                      "rounded-xl border px-3 py-2 text-left transition-colors",
                      mode === "copy"
                        ? "border-zinc-900 bg-zinc-900 text-white"
                        : "border-line bg-surface-elevated hover:border-line-strong"
                    )}
                  >
                    <div className="flex items-center gap-1.5 text-[12px] font-semibold">
                      <Scissors className="h-3.5 w-3.5" />
                      <span>{t("clip.mode.fast")}</span>
                    </div>
                    <p
                      className={cn(
                        "mt-0.5 text-[11px] leading-snug",
                        mode === "copy" ? "text-zinc-300" : "text-ink-muted"
                      )}
                    >
                      {t("recut.modeFastDesc")}
                    </p>
                  </button>

                  <button
                    type="button"
                    data-testid="btn-recut-mode-smart"
                    onClick={() => setMode("smart_cut")}
                    className={cn(
                      "rounded-xl border px-3 py-2 text-left transition-colors",
                      mode === "smart_cut"
                        ? "border-indigo-700 bg-indigo-700 text-white"
                        : "border-line bg-surface-elevated hover:border-line-strong"
                    )}
                  >
                    <div className="flex items-center gap-1.5 text-[12px] font-semibold">
                      <Sparkles className="h-3.5 w-3.5" />
                      <span>{t("clip.mode.precise")}</span>
                    </div>
                    <p
                      className={cn(
                        "mt-0.5 text-[11px] leading-snug",
                        mode === "smart_cut" ? "text-indigo-100" : "text-ink-muted"
                      )}
                    >
                      {t("recut.modePreciseDesc")}
                    </p>
                  </button>
                </div>
              </div>

              {error ? (
                <div className="flex items-center gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">
                  <AlertCircle className="h-4 w-4 shrink-0" />
                  <span>{error}</span>
                </div>
              ) : null}
            </div>
          </div>

          {/* Sticky Footer Actions */}
          <div className="flex shrink-0 items-center justify-end gap-2 border-t border-line bg-surface-elevated/40 px-5 py-3">
            <button
              type="button"
              disabled={submitting}
              onClick={onClose}
              className="inline-flex h-9 items-center rounded-lg border border-line bg-white px-3.5 text-[12.5px] font-medium text-ink-secondary transition-colors hover:bg-surface-elevated hover:text-ink disabled:opacity-50"
            >
              {t("common.cancel")}
            </button>
            <button
              type="button"
              data-testid="btn-submit-recut-replace"
              disabled={submitting || !durationValid}
              title={t("recut.replaceOriginalDesc")}
              onClick={() => void submitRecut(false)}
              className="inline-flex h-9 items-center gap-1.5 rounded-lg border border-line-strong bg-white px-3.5 text-[12.5px] font-medium text-ink transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {submittingAction === "replace" ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <RotateCcw className="h-3.5 w-3.5" />
              )}
              <span>{t("recut.replaceOriginal")}</span>
            </button>
            <button
              type="submit"
              data-testid="btn-submit-recut"
              disabled={submitting || !durationValid}
              className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-4 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {submittingAction === "new" ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Scissors className="h-3.5 w-3.5" />
              )}
              <span>{t("recut.saveAsNew")}</span>
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
