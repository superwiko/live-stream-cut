import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import {
  AlertCircle,
  AlertTriangle,
  Captions,
  Check,
  Download,
  Film,
  FolderSearch,
  Loader2,
  MoreHorizontal,
  Pencil,
  Play,
  RotateCcw,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";

import { useI18n, type I18nKey } from "@/i18n";
import { api } from "@/lib/api";
import { cn, formatBytes, formatDurationMs } from "@/lib/format";
import type { Clip, ClipStatus, Orientation } from "@/types/api";

const CLIP_STATUS_META: Record<ClipStatus, { labelKey: I18nKey; className: string }> = {
  queued: { labelKey: "clip.status.queued", className: "bg-zinc-100 text-zinc-700" },
  exporting: { labelKey: "clip.status.exporting", className: "bg-sky-100 text-sky-800" },
  ready: { labelKey: "clip.status.ready", className: "bg-emerald-100 text-emerald-800" },
  failed: { labelKey: "clip.status.failed", className: "bg-red-100 text-red-700" },
};

export interface ClipCardProps {
  clip: Clip;
  orientation?: Orientation;
  resolution?: string;
  rawPurged?: boolean;
  onPlay: (clip: Clip) => void;
  onRename: (clip: Clip, title: string) => Promise<void> | void;
  onRetry: (clip: Clip) => Promise<void> | void;
  onReveal: (clip: Clip) => Promise<void> | void;
  onDelete: (clip: Clip) => Promise<void> | void;
  onRecut?: (clip: Clip) => void;
  onTranscribe?: (clip: Clip) => Promise<void> | void;
  onOpenSubtitles?: (clip: Clip) => void;
}

export function ClipCard({
  clip,
  orientation = "landscape",
  resolution,
  rawPurged = false,
  onPlay,
  onRename,
  onRetry,
  onReveal,
  onDelete,
  onRecut,
  onTranscribe,
  onOpenSubtitles,
}: ClipCardProps) {
  const { t } = useI18n();
  const [editing, setEditing] = useState(false);
  const [draftTitle, setDraftTitle] = useState(clip.title);
  const [savingTitle, setSavingTitle] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [busyAction, setBusyAction] = useState<
    "retry" | "reveal" | "delete" | "transcribe" | null
  >(null);
  const [thumbError, setThumbError] = useState(false);

  const inputRef = useRef<HTMLInputElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const cancelEditRef = useRef(false);
  const isSubmittingRef = useRef(false);

  useEffect(() => {
    if (!menuOpen) return;
    const handlePointerDown = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
    };
    const handleKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") {
        setMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [menuOpen]);

  // Reset thumbnail error state if clip updates (e.g. after retry succeeds)
  useEffect(() => {
    setThumbError(false);
  }, [clip.updated_at, clip.thumb_name, clip.status]);

  useEffect(() => {
    if (!editing) {
      isSubmittingRef.current = false;
      setDraftTitle(clip.title);
    }
  }, [clip.title, editing]);

  useEffect(() => {
    if (editing && inputRef.current) {
      inputRef.current.focus();
      inputRef.current.select();
    }
  }, [editing]);

  const statusMeta = CLIP_STATUS_META[clip.status];
  const isPending = clip.status === "queued" || clip.status === "exporting";
  const isReady = clip.status === "ready";
  const isFailed = clip.status === "failed";
  const isPortrait = orientation === "portrait";
  const displayTitle = clip.title || clip.file_name;

  const startEditing = () => {
    cancelEditRef.current = false;
    isSubmittingRef.current = false;
    setDraftTitle(clip.title);
    setEditing(true);
  };

  const commitTitle = async () => {
    if (isSubmittingRef.current || savingTitle) return;
    if (cancelEditRef.current) {
      cancelEditRef.current = false;
      setEditing(false);
      setDraftTitle(clip.title);
      return;
    }
    const next = draftTitle.trim();
    if (next === clip.title.trim()) {
      setEditing(false);
      return;
    }
    isSubmittingRef.current = true;
    setSavingTitle(true);
    try {
      await onRename(clip, next);
      setEditing(false);
    } catch {
      // Keep editor open or restore on failure; caller already shows toast
      setDraftTitle(clip.title);
      setEditing(false);
    } finally {
      setSavingTitle(false);
    }
  };

  const handleTitleKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    e.stopPropagation();
    if (e.key === "Enter") {
      e.preventDefault();
      void commitTitle();
    } else if (e.key === "Escape") {
      e.preventDefault();
      cancelEditRef.current = true;
      setEditing(false);
      setDraftTitle(clip.title);
    }
  };

  const handleRetry = async () => {
    if (busyAction || rawPurged) return;
    setBusyAction("retry");
    try {
      await onRetry(clip);
    } finally {
      setBusyAction(null);
    }
  };

  const handleReveal = async () => {
    if (busyAction) return;
    setBusyAction("reveal");
    try {
      await onReveal(clip);
    } finally {
      setBusyAction(null);
    }
  };

  const handleConfirmDelete = async () => {
    if (busyAction) return;
    setBusyAction("delete");
    try {
      await onDelete(clip);
    } finally {
      setBusyAction(null);
      setConfirmDelete(false);
    }
  };

  const handleTranscribe = async () => {
    if (busyAction || !onTranscribe) return;
    setBusyAction("transcribe");
    try {
      await onTranscribe(clip);
    } finally {
      setBusyAction(null);
    }
  };

  const subtitleStatus = clip.subtitle_status ?? "idle";
  const isSubtitleBusy = subtitleStatus === "queued" || subtitleStatus === "running";
  const isSubtitleReady = subtitleStatus === "ready";
  const isSubtitleFailed = subtitleStatus === "failed";

  return (
    <article
      data-testid={`clip-card-${clip.seq_no}`}
      data-clip-status={clip.status}
      className="group rounded-xl border border-line bg-surface-panel p-2.5 shadow-sm transition-colors hover:border-line-strong"
    >
      <div className="flex items-start gap-2.5">
        {/* Thumbnail area */}
        <div
          className={cn(
            "relative shrink-0 overflow-hidden rounded-lg border border-zinc-200/80 bg-zinc-950",
            isPortrait ? "h-[86px] w-[54px]" : "h-[64px] w-[104px]"
          )}
        >
          {isPending ? (
            <div className="flex h-full w-full animate-pulse flex-col items-center justify-center gap-1 bg-zinc-900 px-1 text-center text-sky-300">
              <Loader2 className="h-4 w-4 animate-spin" />
              <span className="text-[10px] font-medium leading-tight">
                {clip.status === "queued" ? t("clip.status.queued") : t("clip.status.exporting")}
              </span>
            </div>
          ) : isReady ? (
            <button
              type="button"
              data-testid={`btn-play-clip-${clip.seq_no}`}
              onClick={() => onPlay(clip)}
              title={t("clip.playTitle")}
              className="group/thumb relative flex h-full w-full items-center justify-center overflow-hidden bg-black focus:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              {clip.thumb_name && !thumbError ? (
                <img
                  src={api.clips.thumbUrl(clip.id, clip.updated_at)}
                  alt={displayTitle}
                  loading="lazy"
                  onError={() => setThumbError(true)}
                  className="h-full w-full object-cover transition-transform duration-200 group-hover/thumb:scale-105"
                />
              ) : (
                <Film className="h-5 w-5 text-zinc-500" />
              )}
              <span className="absolute inset-0 flex items-center justify-center bg-black/25 opacity-0 transition-opacity group-hover/thumb:opacity-100">
                <span className="flex h-7 w-7 items-center justify-center rounded-full bg-white/90 text-zinc-900 shadow">
                  <Play className="ml-0.5 h-3.5 w-3.5 fill-current" />
                </span>
              </span>
            </button>
          ) : (
            <div className="flex h-full w-full flex-col items-center justify-center gap-1 bg-red-950/80 px-1 text-center text-red-300">
              <AlertCircle className="h-4 w-4 shrink-0" />
              <span className="text-[10px] font-medium leading-tight">
                {t("clip.status.failed")}
              </span>
            </div>
          )}
        </div>

        {/* Body */}
        <div className="min-w-0 flex-1">
          {/* Header row: seq badge + inline editable title + status pill */}
          <div className="flex items-start justify-between gap-1.5">
            <div className="flex min-w-0 flex-1 items-center gap-1.5">
              <span className="shrink-0 rounded bg-surface-muted px-1.5 py-0.5 font-mono text-[10.5px] font-semibold text-ink-secondary">
                #{String(clip.seq_no).padStart(3, "0")}
              </span>

              {editing ? (
                <div className="flex min-w-0 flex-1 items-center gap-1">
                  <input
                    ref={inputRef}
                    type="text"
                    data-testid={`input-clip-title-${clip.seq_no}`}
                    value={draftTitle}
                    onChange={(e) => setDraftTitle(e.target.value)}
                    onKeyDown={handleTitleKeyDown}
                    onBlur={() => void commitTitle()}
                    disabled={savingTitle}
                    placeholder={clip.file_name}
                    maxLength={200}
                    className="h-6 min-w-0 flex-1 rounded border border-accent bg-white px-1.5 text-[12px] font-medium text-ink outline-none"
                  />
                  {savingTitle ? (
                    <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent" />
                  ) : null}
                </div>
              ) : (
                <button
                  type="button"
                  data-testid={`btn-edit-title-${clip.seq_no}`}
                  onClick={startEditing}
                  title={t("clip.editTitleTooltip")}
                  className="group/title flex min-w-0 flex-1 items-center gap-1 rounded px-0.5 text-left transition-colors hover:bg-surface-muted/70"
                >
                  <span className="truncate text-[12.5px] font-semibold text-ink">
                    {displayTitle}
                  </span>
                  <Pencil className="h-3 w-3 shrink-0 text-ink-muted opacity-0 transition-opacity group-hover/title:opacity-100 group-hover:opacity-70" />
                </button>
              )}
            </div>

            <span
              className={cn(
                "shrink-0 rounded-md px-1.5 py-0.5 text-[10.5px] font-medium",
                statusMeta.className
              )}
            >
              {t(statusMeta.labelKey)}
            </span>
          </div>

          {/* Time range & duration */}
          <div className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 font-mono text-[11px] tabular-nums text-ink-muted">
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

          {/* Tags row: orientation/resolution, mode, gap warning */}
          <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[10.5px]">
            {resolution ? (
              <span className="rounded bg-surface-elevated px-1.5 py-0.5 font-mono text-ink-secondary ring-1 ring-inset ring-line">
                {isPortrait ? t("common.portrait") : t("common.landscape")} {resolution}
              </span>
            ) : null}
            {clip.mode === "smart_cut" ? (
              <span className="inline-flex items-center gap-0.5 rounded bg-indigo-50 px-1.5 py-0.5 font-medium text-indigo-700 ring-1 ring-inset ring-indigo-200">
                <Sparkles className="h-2.5 w-2.5" />
                <span>{t("clip.mode.precise")}</span>
              </span>
            ) : (
              <span className="rounded bg-surface-elevated px-1.5 py-0.5 text-ink-secondary ring-1 ring-inset ring-line">
                {t("clip.mode.fast")}
              </span>
            )}
            {clip.has_gap ? (
              <span className="inline-flex items-center gap-1 rounded bg-amber-100 px-1.5 py-0.5 font-medium text-amber-800">
                <AlertTriangle className="h-3 w-3" />
                {t("clip.hasGap", { sec: Math.max(1, Math.round(clip.gap_ms / 1000)) })}
              </span>
            ) : null}
          </div>

          {/* Error detail if failed */}
          {isFailed && clip.error ? (
            <p
              className="mt-1.5 line-clamp-2 rounded bg-red-50 px-2 py-1 text-[11px] text-red-700"
              title={clip.error}
            >
              {clip.error}
            </p>
          ) : null}

          {/* Subtitle error hint if clip ready but subtitle failed */}
          {isReady && isSubtitleFailed ? (
            <p
              data-testid={`clip-subtitle-error-${clip.seq_no}`}
              className="mt-1.5 line-clamp-1 flex items-center gap-1 rounded bg-red-50 px-2 py-0.5 text-[10.5px] text-red-700"
              title={clip.subtitle_error || t("clip.subtitleErrorTooltip")}
            >
              <AlertCircle className="h-3 w-3 shrink-0" />
              <span className="truncate">
                {t("clip.subtitleErrorLine", {
                  error: clip.subtitle_error || t("clip.subtitleErrorRetryHint"),
                })}
              </span>
            </p>
          ) : null}
        </div>
      </div>

      {/* Footer action bar */}
      <div className="mt-2 flex items-center justify-between gap-2 border-t border-line/80 pt-2">
        {confirmDelete ? (
          <div className="flex w-full items-center justify-between gap-2 rounded-lg bg-red-50 px-2.5 py-1 text-[11.5px] text-red-800">
            <span className="font-medium">{t("clip.confirmDeletePrompt")}</span>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                data-testid={`btn-confirm-delete-${clip.seq_no}`}
                disabled={busyAction === "delete"}
                onClick={() => void handleConfirmDelete()}
                className="inline-flex h-6 items-center gap-1 rounded bg-red-600 px-2 text-[11px] font-medium text-white transition-colors hover:bg-red-700 disabled:opacity-50"
              >
                {busyAction === "delete" ? (
                  <Loader2 className="h-3 w-3 animate-spin" />
                ) : (
                  <Check className="h-3 w-3" />
                )}
                <span>{t("clip.confirmDelete")}</span>
              </button>
              <button
                type="button"
                disabled={busyAction === "delete"}
                onClick={() => setConfirmDelete(false)}
                className="inline-flex h-6 items-center gap-0.5 rounded border border-red-200 bg-white px-2 text-[11px] font-medium text-ink-secondary hover:bg-zinc-50"
              >
                <X className="h-3 w-3" />
                <span>{t("common.cancel")}</span>
              </button>
            </div>
          </div>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-1.5">
              {isReady ? (
                <>
                  {onRecut && !rawPurged ? (
                    <button
                      type="button"
                      data-testid={`btn-recut-clip-${clip.seq_no}`}
                      onClick={() => onRecut(clip)}
                      title={t("clip.adjustTooltip")}
                      className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-surface-elevated px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700"
                    >
                      <SlidersHorizontal className="h-3 w-3" />
                      <span>{t("clip.adjust")}</span>
                    </button>
                  ) : null}

                  {/* Subtitle action */}
                  {isSubtitleBusy ? (
                    <span
                      data-testid={`badge-clip-subtitles-running-${clip.seq_no}`}
                      className="inline-flex h-6 items-center gap-1 rounded-full border border-sky-200 bg-sky-50 px-2 text-[11px] font-medium text-sky-800"
                    >
                      <Loader2 className="h-3 w-3 animate-spin" />
                      <span>{t("clip.subtitlesGenerating")}</span>
                    </span>
                  ) : isSubtitleReady ? (
                    <button
                      type="button"
                      data-testid={`btn-open-subtitles-clip-${clip.seq_no}`}
                      onClick={() => (onOpenSubtitles ? onOpenSubtitles(clip) : onPlay(clip))}
                      title={t("clip.viewSubtitles")}
                      className="inline-flex h-6 items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2 text-[11px] font-medium text-emerald-800 transition-colors hover:border-emerald-300 hover:bg-emerald-100"
                    >
                      <Captions className="h-3 w-3" />
                      <span>{t("clip.subtitles")}</span>
                    </button>
                  ) : onTranscribe ? (
                    <button
                      type="button"
                      data-testid={`btn-transcribe-clip-${clip.seq_no}`}
                      disabled={busyAction === "transcribe"}
                      onClick={() => void handleTranscribe()}
                      title={
                        isSubtitleFailed
                          ? t("clip.transcribeFailedTooltip", {
                              error: clip.subtitle_error || t("common.unknownError"),
                            })
                          : t("clip.transcribeTooltip")
                      }
                      className={cn(
                        "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors disabled:opacity-50",
                        isSubtitleFailed
                          ? "border-red-200 bg-red-50 text-red-700 hover:border-red-300 hover:bg-red-100"
                          : "border-line bg-surface-elevated text-ink-secondary hover:border-emerald-300 hover:bg-emerald-50 hover:text-emerald-800"
                      )}
                    >
                      {busyAction === "transcribe" ? (
                        <Loader2 className="h-3 w-3 animate-spin" />
                      ) : (
                        <Captions className="h-3 w-3" />
                      )}
                      <span>{t("clip.generateSubtitles")}</span>
                    </button>
                  ) : null}
                </>
              ) : isFailed ? (
                <>
                  <button
                    type="button"
                    data-testid={`btn-retry-clip-${clip.seq_no}`}
                    disabled={busyAction === "retry" || rawPurged}
                    title={
                      rawPurged ? t("clip.retryDisabledPurged") : t("clip.retryTooltip")
                    }
                    onClick={() => void handleRetry()}
                    className="inline-flex h-6 items-center gap-1 rounded-md border border-amber-300 bg-amber-50 px-2 text-[11px] font-medium text-amber-900 transition-colors hover:bg-amber-100 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    {busyAction === "retry" ? (
                      <Loader2 className="h-3 w-3 animate-spin" />
                    ) : (
                      <RotateCcw className="h-3 w-3" />
                    )}
                    <span>{t("clip.retryExport")}</span>
                  </button>
                  {onRecut && !rawPurged ? (
                    <button
                      type="button"
                      data-testid={`btn-recut-clip-${clip.seq_no}`}
                      onClick={() => onRecut(clip)}
                      title={t("clip.adjustTooltip")}
                      className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-surface-elevated px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700"
                    >
                      <SlidersHorizontal className="h-3 w-3" />
                      <span>{t("clip.adjust")}</span>
                    </button>
                  ) : null}
                </>
              ) : (
                <span className="inline-flex items-center gap-1 text-[11px] text-ink-muted">
                  <Loader2 className="h-3 w-3 animate-spin text-sky-600" />
                  <span>{t("clip.exportingStatus")}</span>
                </span>
              )}
            </div>

            <div ref={menuRef} className="relative">
              <button
                type="button"
                data-testid={`btn-clip-more-${clip.seq_no}`}
                aria-label={t("common.moreActions")}
                aria-expanded={menuOpen}
                onClick={() => setMenuOpen((v) => !v)}
                className="inline-flex h-6 w-6 items-center justify-center rounded-md text-ink-muted transition-colors hover:bg-surface-muted hover:text-ink"
              >
                <MoreHorizontal className="h-3.5 w-3.5" />
              </button>

              {menuOpen ? (
                <div
                  role="menu"
                  className="absolute bottom-full right-0 z-30 mb-1 w-48 rounded-xl border border-line bg-white p-1 text-[12px] shadow-lg"
                >
                  {isReady ? (
                    <button
                      type="button"
                      role="menuitem"
                      data-testid={`btn-reveal-clip-${clip.seq_no}`}
                      disabled={busyAction === "reveal"}
                      onClick={() => {
                        setMenuOpen(false);
                        void handleReveal();
                      }}
                      className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated disabled:opacity-50"
                    >
                      <FolderSearch className="h-3.5 w-3.5 text-ink-secondary" />
                      <span>{t("common.revealInFinder")}</span>
                    </button>
                  ) : null}

                  <button
                    type="button"
                    role="menuitem"
                    data-testid={`btn-rename-clip-${clip.seq_no}`}
                    onClick={() => {
                      setMenuOpen(false);
                      startEditing();
                    }}
                    className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated"
                  >
                    <Pencil className="h-3.5 w-3.5 text-ink-secondary" />
                    <span>{t("clip.rename")}</span>
                  </button>

                  {isReady && isSubtitleReady ? (
                    <a
                      href={api.clips.subtitleDownloadUrl(clip.id, "srt")}
                      download={clip.subtitle_srt_name ?? undefined}
                      role="menuitem"
                      data-testid={`btn-download-srt-clip-${clip.seq_no}`}
                      onClick={() => setMenuOpen(false)}
                      className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-ink transition-colors hover:bg-surface-elevated"
                    >
                      <Download className="h-3.5 w-3.5 text-ink-secondary" />
                      <span>{t("clip.downloadSrt")}</span>
                    </a>
                  ) : null}

                  <div className="my-1 border-t border-line" />

                  <button
                    type="button"
                    role="menuitem"
                    data-testid={`btn-delete-clip-${clip.seq_no}`}
                    onClick={() => {
                      setMenuOpen(false);
                      setConfirmDelete(true);
                    }}
                    className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left font-medium text-red-600 transition-colors hover:bg-red-50"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    <span>{t("clip.delete")}</span>
                  </button>
                </div>
              ) : null}
            </div>
          </>
        )}
      </div>
    </article>
  );
}
