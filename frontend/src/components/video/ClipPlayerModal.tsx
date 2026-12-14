import { useEffect, useState } from "react";
import {
  AlertTriangle,
  Clock,
  Film,
  FolderSearch,
  HardDrive,
  Loader2,
  Monitor,
  Smartphone,
  Sparkles,
  X,
} from "lucide-react";

import { api, ApiError } from "@/lib/api";
import { cn, formatBytes, formatDurationMs } from "@/lib/format";
import { toast } from "@/store/useToastStore";
import type { Clip, Orientation } from "@/types/api";

export type ClipPlayerModalProps =
  | {
      clip: Clip | null;
      mediaUrl?: undefined;
      title?: undefined;
      subtitle?: undefined;
      badge?: undefined;
      orientation?: Orientation;
      resolution?: string;
      onClose: () => void;
      onReveal?: (clip: Clip) => Promise<void> | void;
    }
  | {
      clip?: null | undefined;
      mediaUrl: string | null;
      title: string;
      subtitle?: string;
      badge?: string;
      orientation?: Orientation;
      resolution?: string;
      onClose: () => void;
      onReveal?: () => Promise<void> | void;
    };

export function ClipPlayerModal(props: ClipPlayerModalProps) {
  const { orientation = "landscape", resolution, onClose } = props;
  const [revealing, setRevealing] = useState(false);

  const activeClip = props.clip ?? null;
  const activeMediaUrl = activeClip
    ? api.clips.mediaUrl(activeClip.id, activeClip.updated_at)
    : (props.mediaUrl ?? null);
  const isOpen = Boolean(activeClip || activeMediaUrl);

  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [isOpen, onClose]);

  if (!isOpen || !activeMediaUrl) return null;

  const isPortrait = orientation === "portrait";
  const displayTitle = activeClip
    ? activeClip.title || activeClip.file_name
    : (props.title ?? "视频回放");
  const videoKey = activeClip
    ? `${activeClip.id}-${activeClip.updated_at}`
    : activeMediaUrl;
  const canReveal = Boolean(activeClip || props.onReveal);

  const handleReveal = async () => {
    if (revealing || !canReveal) return;
    setRevealing(true);
    try {
      if (activeClip) {
        if (props.onReveal) {
          await (props.onReveal as (clip: Clip) => Promise<void> | void)(activeClip);
        } else {
          await api.clips.reveal(activeClip.id);
          toast.success("已在 Finder 中定位该切片文件");
        }
      } else if (props.onReveal) {
        await (props.onReveal as () => Promise<void> | void)();
      }
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "Finder 定位失败");
    } finally {
      setRevealing(false);
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`回放视频 ${displayTitle}`}
      data-testid="clip-player-modal"
      data-orientation={orientation}
      onClick={onClose}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={cn(
          "flex max-h-[92vh] w-full flex-col overflow-hidden rounded-2xl border border-zinc-800 bg-zinc-950 text-zinc-100 shadow-2xl",
          isPortrait ? "max-w-[500px]" : "max-w-4xl"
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
                <span>{props.badge ?? "整场母带 MP4"}</span>
              </span>
            )}
            <h3 className="truncate text-[14px] font-semibold text-white" title={displayTitle}>
              {displayTitle}
            </h3>
            {activeClip ? (
              activeClip.mode === "smart_cut" ? (
                <span className="inline-flex shrink-0 items-center gap-1 rounded-md border border-indigo-400/30 bg-indigo-500/20 px-1.5 py-0.5 text-[10.5px] font-medium text-indigo-200">
                  <Sparkles className="h-2.5 w-2.5" />
                  <span>帧级精准</span>
                </span>
              ) : (
                <span className="shrink-0 rounded-md border border-white/10 bg-white/5 px-1.5 py-0.5 text-[10.5px] font-medium text-zinc-300">
                  极速无损
                </span>
              )
            ) : null}
          </div>

          <button
            type="button"
            data-testid="btn-close-player-modal"
            onClick={onClose}
            aria-label="关闭回放弹窗"
            className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-zinc-400 transition-colors hover:bg-white/10 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Video stage */}
        <div className="relative flex min-h-0 flex-1 items-center justify-center bg-black p-3">
          <video
            key={videoKey}
            data-testid="clip-player-video"
            src={activeMediaUrl}
            controls
            autoPlay
            playsInline
            className={cn(
              "rounded-lg bg-black object-contain outline-none",
              isPortrait
                ? "max-h-[70vh] w-auto max-w-full"
                : "max-h-[68vh] w-full max-w-full"
            )}
          />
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
                <span>时长 {formatDurationMs(activeClip.duration_ms)}</span>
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
                {(activeClip || props.subtitle) ? <span className="text-zinc-600">·</span> : null}
                <span className="inline-flex items-center gap-1">
                  {isPortrait ? (
                    <Smartphone className="h-3.5 w-3.5 text-zinc-400" />
                  ) : (
                    <Monitor className="h-3.5 w-3.5 text-zinc-400" />
                  )}
                  {isPortrait ? "竖屏" : "横屏"} {resolution}
                </span>
              </>
            ) : null}

            {activeClip?.has_gap ? (
              <span className="inline-flex items-center gap-1 rounded bg-amber-500/20 px-1.5 py-0.5 font-sans text-[11px] font-medium text-amber-200">
                <AlertTriangle className="h-3 w-3" />
                含 {Math.max(1, Math.round(activeClip.gap_ms / 1000))} 秒断流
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
                <span>在 Finder 中定位</span>
              </button>
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
