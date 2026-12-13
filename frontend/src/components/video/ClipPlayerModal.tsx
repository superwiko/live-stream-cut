import { useEffect, useState } from "react";
import {
  AlertTriangle,
  Clock,
  FolderSearch,
  HardDrive,
  Loader2,
  Monitor,
  Smartphone,
  X,
} from "lucide-react";

import { api, ApiError } from "@/lib/api";
import { cn, formatBytes, formatDurationMs } from "@/lib/format";
import { toast } from "@/store/useToastStore";
import type { Clip, Orientation } from "@/types/api";

export interface ClipPlayerModalProps {
  clip: Clip | null;
  orientation?: Orientation;
  resolution?: string;
  onClose: () => void;
  onReveal?: (clip: Clip) => Promise<void> | void;
}

export function ClipPlayerModal({
  clip,
  orientation = "landscape",
  resolution,
  onClose,
  onReveal,
}: ClipPlayerModalProps) {
  const [revealing, setRevealing] = useState(false);

  useEffect(() => {
    if (!clip) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [clip, onClose]);

  if (!clip) return null;

  const isPortrait = orientation === "portrait";
  const displayTitle = clip.title || clip.file_name;

  const handleReveal = async () => {
    if (revealing) return;
    setRevealing(true);
    try {
      if (onReveal) {
        await onReveal(clip);
      } else {
        await api.clips.reveal(clip.id);
        toast.success("已在 Finder 中定位该切片文件");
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
      aria-label={`回放切片 ${displayTitle}`}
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
            <span className="shrink-0 rounded bg-white/10 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-zinc-200">
              #{String(clip.seq_no).padStart(3, "0")}
            </span>
            <h3 className="truncate text-[14px] font-semibold text-white" title={displayTitle}>
              {displayTitle}
            </h3>
            <span className="shrink-0 rounded-md border border-white/10 bg-white/5 px-1.5 py-0.5 text-[10.5px] font-medium text-zinc-300">
              {clip.mode === "copy" ? "极速无损" : "帧级精准"}
            </span>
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
            key={`${clip.id}-${clip.updated_at}`}
            data-testid="clip-player-video"
            src={api.clips.mediaUrl(clip.id)}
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
            <span className="inline-flex items-center gap-1.5">
              <Clock className="h-3.5 w-3.5 text-zinc-400" />
              {formatDurationMs(clip.start_ms)} → {formatDurationMs(clip.end_ms)}
            </span>
            <span className="text-zinc-600">·</span>
            <span>时长 {formatDurationMs(clip.duration_ms)}</span>
            {clip.size_bytes > 0 ? (
              <>
                <span className="text-zinc-600">·</span>
                <span className="inline-flex items-center gap-1">
                  <HardDrive className="h-3.5 w-3.5 text-zinc-400" />
                  {formatBytes(clip.size_bytes)}
                </span>
              </>
            ) : null}
            {resolution ? (
              <>
                <span className="text-zinc-600">·</span>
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
            {clip.has_gap ? (
              <span className="inline-flex items-center gap-1 rounded bg-amber-500/20 px-1.5 py-0.5 font-sans text-[11px] font-medium text-amber-200">
                <AlertTriangle className="h-3 w-3" />
                含 {Math.max(1, Math.round(clip.gap_ms / 1000))} 秒断流
              </span>
            ) : null}
          </div>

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
        </div>
      </div>
    </div>
  );
}
