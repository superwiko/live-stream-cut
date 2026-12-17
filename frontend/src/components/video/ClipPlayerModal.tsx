import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Captions,
  Clock,
  Film,
  FolderSearch,
  HardDrive,
  Loader2,
  Monitor,
  PanelRightClose,
  PanelRightOpen,
  Smartphone,
  Sparkles,
  X,
} from "lucide-react";

import {
  findActiveSubtitleSegment,
  SubtitlePanel,
  useSubtitleDetail,
  type SubtitleTarget,
} from "@/components/video/SubtitlePanel";
import { useI18n } from "@/i18n";
import { api, ApiError } from "@/lib/api";
import { cn, formatBytes, formatDurationMs } from "@/lib/format";
import { toast } from "@/store/useToastStore";
import type { Clip, Orientation } from "@/types/api";

export type { SubtitleTarget };

interface ClipPlayerModalCommonProps {
  orientation?: Orientation;
  resolution?: string;
  subtitleTarget?: SubtitleTarget;
  defaultSubtitlesOpen?: boolean;
  onClose: () => void;
}

export type ClipPlayerModalProps =
  | (ClipPlayerModalCommonProps & {
      clip: Clip | null;
      mediaUrl?: undefined;
      mediaKey?: undefined;
      title?: undefined;
      subtitle?: undefined;
      badge?: undefined;
      onReveal?: (clip: Clip) => Promise<void> | void;
    })
  | (ClipPlayerModalCommonProps & {
      clip?: null | undefined;
      mediaUrl: string | null;
      mediaKey?: string;
      title: string;
      subtitle?: string;
      badge?: string;
      onReveal?: () => Promise<void> | void;
    });

export function ClipPlayerModal(props: ClipPlayerModalProps) {
  const { t } = useI18n();
  const {
    orientation = "landscape",
    resolution,
    subtitleTarget,
    defaultSubtitlesOpen = true,
    onClose,
  } = props;

  const [revealing, setRevealing] = useState(false);
  const [subtitlesOpen, setSubtitlesOpen] = useState(defaultSubtitlesOpen);
  const [ccEnabled, setCcEnabled] = useState(true);
  const [currentTimeMs, setCurrentTimeMs] = useState<number>(0);

  const videoRef = useRef<HTMLVideoElement | null>(null);

  const activeClip = props.clip ?? null;
  // Key video playback strictly on media-content attributes so subtitle status updates
  // or title edits never reload <video> and reset playback back to 00:00.
  const mediaFingerprint = activeClip
    ? `${activeClip.file_name}-${activeClip.size_bytes}-${activeClip.start_ms}-${activeClip.end_ms}-${activeClip.mode}`
    : "";
  const activeMediaUrl = activeClip
    ? api.clips.mediaUrl(activeClip.id, mediaFingerprint)
    : (props.mediaUrl ?? null);
  const isOpen = Boolean(activeClip || activeMediaUrl);

  const videoKey = activeClip
    ? `${activeClip.id}-${mediaFingerprint}`
    : (props.mediaKey ?? activeMediaUrl ?? "");

  // Reset playback time & panel state when opening a different media item
  useEffect(() => {
    if (!isOpen) return;
    setCurrentTimeMs(0);
    setSubtitlesOpen(defaultSubtitlesOpen);
  }, [isOpen, videoKey, defaultSubtitlesOpen]);

  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [isOpen, onClose]);

  const subtitleQuery = useSubtitleDetail(subtitleTarget, isOpen && Boolean(subtitleTarget));
  const subtitleDetail = subtitleQuery.data;
  const subtitleSegments = subtitleDetail?.segments ?? [];
  const subtitleReady =
    (subtitleDetail?.subtitle_status ?? subtitleTarget?.status) === "ready" &&
    subtitleSegments.length > 0;
  const activeCcSegment =
    subtitleReady && ccEnabled
      ? findActiveSubtitleSegment(subtitleSegments, currentTimeMs)
      : null;

  if (!isOpen || !activeMediaUrl) return null;

  const isPortrait = orientation === "portrait";
  const hasSubtitlePanel = Boolean(subtitleTarget);
  const showSubtitlePanel = hasSubtitlePanel && subtitlesOpen;
  const displayTitle = activeClip
    ? activeClip.title || activeClip.file_name
    : (props.title ?? t("playerModal.fallbackTitle"));
  const canReveal = Boolean(activeClip || props.onReveal);

  const handleTimeSync = () => {
    const video = videoRef.current;
    if (!video) return;
    setCurrentTimeMs(Math.round(video.currentTime * 1000));
  };

  const handleSeekToMs = (startMs: number) => {
    const video = videoRef.current;
    if (!video) return;
    video.currentTime = Math.max(0, startMs / 1000);
    setCurrentTimeMs(startMs);
    void video.play().catch(() => undefined);
  };

  const handleReveal = async () => {
    if (revealing || !canReveal) return;
    setRevealing(true);
    try {
      if (activeClip) {
        if (props.onReveal) {
          await (props.onReveal as (clip: Clip) => Promise<void> | void)(activeClip);
        } else {
          await api.clips.reveal(activeClip.id);
          toast.success(t("playerModal.toast.revealed"));
        }
      } else if (props.onReveal) {
        await (props.onReveal as () => Promise<void> | void)();
      }
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : t("playerModal.error.revealFailed"));
    } finally {
      setRevealing(false);
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={t("playerModal.ariaLabel", { title: displayTitle })}
      data-testid="clip-player-modal"
      data-orientation={orientation}
      onClick={onClose}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={cn(
          "flex max-h-[92vh] w-full flex-col overflow-hidden rounded-2xl border border-zinc-800 bg-zinc-950 text-zinc-100 shadow-2xl transition-[max-width] duration-200",
          showSubtitlePanel
            ? isPortrait
              ? "max-w-4xl"
              : "max-w-6xl"
            : isPortrait
              ? "max-w-[500px]"
              : "max-w-4xl"
        )}
      >
        {/* Top bar */}
        <div className="flex shrink-0 items-center justify-between gap-3 border-b border-white/10 px-4 py-3">
          <div className="flex min-w-0 items-center gap-2">
            {activeClip ? (
              <span className="shrink-0 rounded bg-white/10 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-zinc-200">
                #{String(activeClip.seq_no).padStart(3, "0")}
              </span>
            ) : (
              <span className="inline-flex shrink-0 items-center gap-1 rounded bg-sky-500/20 px-1.5 py-0.5 text-[11px] font-semibold text-sky-200">
                <Film className="h-3 w-3" />
                <span>{props.badge ?? t("playerModal.fullRecording")}</span>
              </span>
            )}
            <h3 className="truncate text-[14px] font-semibold text-white" title={displayTitle}>
              {displayTitle}
            </h3>
            {activeClip ? (
              activeClip.mode === "smart_cut" ? (
                <span className="inline-flex shrink-0 items-center gap-1 rounded-md border border-indigo-400/30 bg-indigo-500/20 px-1.5 py-0.5 text-[10.5px] font-medium text-indigo-200">
                  <Sparkles className="h-2.5 w-2.5" />
                  <span>{t("clip.mode.precise")}</span>
                </span>
              ) : (
                <span className="shrink-0 rounded-md border border-white/10 bg-white/5 px-1.5 py-0.5 text-[10.5px] font-medium text-zinc-300">
                  {t("clip.mode.fast")}
                </span>
              )
            ) : null}
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            {subtitleReady ? (
              <button
                type="button"
                data-testid="btn-toggle-cc-overlay"
                onClick={() => setCcEnabled((v) => !v)}
                title={ccEnabled ? t("playerModal.hideCc") : t("playerModal.showCc")}
                className={cn(
                  "inline-flex h-7 items-center gap-1 rounded-lg border px-2 font-mono text-[11px] font-semibold transition-colors",
                  ccEnabled
                    ? "border-emerald-400/40 bg-emerald-500/20 text-emerald-200 hover:bg-emerald-500/30"
                    : "border-white/10 bg-white/5 text-zinc-400 hover:bg-white/10 hover:text-zinc-200"
                )}
              >
                <Captions className="h-3.5 w-3.5" />
                <span>CC</span>
              </button>
            ) : null}

            {hasSubtitlePanel ? (
              <button
                type="button"
                data-testid="btn-toggle-subtitle-panel"
                onClick={() => setSubtitlesOpen((v) => !v)}
                title={
                  subtitlesOpen
                    ? t("playerModal.collapseSubtitles")
                    : t("playerModal.expandSubtitles")
                }
                className={cn(
                  "inline-flex h-7 items-center gap-1 rounded-lg border px-2.5 text-[11.5px] font-medium transition-colors",
                  subtitlesOpen
                    ? "border-white/20 bg-white/15 text-white hover:bg-white/20"
                    : "border-white/10 bg-white/5 text-zinc-300 hover:bg-white/15 hover:text-white"
                )}
              >
                {subtitlesOpen ? (
                  <PanelRightClose className="h-3.5 w-3.5" />
                ) : (
                  <PanelRightOpen className="h-3.5 w-3.5" />
                )}
                <span>{t("clip.subtitles")}</span>
              </button>
            ) : null}

            <button
              type="button"
              data-testid="btn-close-player-modal"
              onClick={onClose}
              aria-label={t("playerModal.closeAria")}
              className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-zinc-400 transition-colors hover:bg-white/10 hover:text-white"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Main body: Video Stage + Collapsible Interactive Subtitle Panel */}
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden lg:flex-row">
          {/* Video stage */}
          <div className="relative flex min-h-0 flex-1 items-center justify-center overflow-hidden bg-black p-3">
            <video
              ref={videoRef}
              key={videoKey}
              data-testid="clip-player-video"
              src={activeMediaUrl}
              controls
              autoPlay
              playsInline
              onTimeUpdate={handleTimeSync}
              onSeeked={handleTimeSync}
              className={cn(
                "rounded-lg bg-black object-contain outline-none",
                isPortrait
                  ? "max-h-[66vh] w-auto max-w-full"
                  : "max-h-[66vh] w-full max-w-full"
              )}
            />

            {/* Optional CC floating subtitle overlay */}
            {activeCcSegment ? (
              <div
                data-testid="video-cc-overlay"
                className="pointer-events-none absolute inset-x-4 bottom-14 z-10 flex justify-center"
              >
                <div className="max-w-[92%] rounded-lg bg-black/75 px-3.5 py-1.5 text-center text-[13.5px] font-medium leading-snug text-white shadow-lg ring-1 ring-white/10 backdrop-blur-sm">
                  {activeCcSegment.text}
                </div>
              </div>
            ) : null}
          </div>

          {/* Right docked Subtitle Panel */}
          {showSubtitlePanel && subtitleTarget ? (
            <SubtitlePanel
              target={subtitleTarget}
              enabled={isOpen}
              currentTimeMs={currentTimeMs}
              onSeek={handleSeekToMs}
              className="h-[280px] shrink-0 border-t border-white/10 lg:h-auto lg:w-[368px] lg:border-l lg:border-t-0 xl:w-[400px]"
            />
          ) : null}
        </div>

        {/* Metadata & Footer actions */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-t border-white/10 bg-zinc-900/80 px-4 py-3 text-[12px]">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 font-mono tabular-nums text-zinc-300">
            {activeClip ? (
              <>
                <span className="inline-flex items-center gap-1.5">
                  <Clock className="h-3.5 w-3.5 text-zinc-400" />
                  {formatDurationMs(activeClip.start_ms)} → {formatDurationMs(activeClip.end_ms)}
                </span>
                <span className="text-zinc-600">·</span>
                <span>
                  {t("playerModal.duration", { duration: formatDurationMs(activeClip.duration_ms) })}
                </span>
                {activeClip.size_bytes > 0 ? (
                  <>
                    <span className="text-zinc-600">·</span>
                    <span className="inline-flex items-center gap-1">
                      <HardDrive className="h-3.5 w-3.5 text-zinc-400" />
                      {formatBytes(activeClip.size_bytes)}
                    </span>
                  </>
                ) : null}
              </>
            ) : props.subtitle ? (
              <span className="font-sans text-zinc-300">{props.subtitle}</span>
            ) : null}

            {resolution ? (
              <>
                {activeClip || props.subtitle ? <span className="text-zinc-600">·</span> : null}
                <span className="inline-flex items-center gap-1">
                  {isPortrait ? (
                    <Smartphone className="h-3.5 w-3.5 text-zinc-400" />
                  ) : (
                    <Monitor className="h-3.5 w-3.5 text-zinc-400" />
                  )}
                  {isPortrait ? t("common.portrait") : t("common.landscape")} {resolution}
                </span>
              </>
            ) : null}

            {activeClip?.has_gap ? (
              <span className="inline-flex items-center gap-1 rounded bg-amber-500/20 px-1.5 py-0.5 font-sans text-[11px] font-medium text-amber-200">
                <AlertTriangle className="h-3 w-3" />
                {t("clip.hasGap", { sec: Math.max(1, Math.round(activeClip.gap_ms / 1000)) })}
              </span>
            ) : null}
          </div>

          {canReveal ? (
            <div className="flex items-center gap-2">
              <button
                type="button"
                data-testid="btn-modal-reveal"
                disabled={revealing}
                onClick={() => void handleReveal()}
                className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-white/15 bg-white/10 px-3 text-[12px] font-medium text-white transition-colors hover:bg-white/20 disabled:opacity-50"
              >
                {revealing ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <FolderSearch className="h-3.5 w-3.5" />
                )}
                <span>{t("common.revealInFinder")}</span>
              </button>
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
