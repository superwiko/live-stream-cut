import { useEffect, useState, type FormEvent } from "react";
import { AlertCircle, Clock, Loader2, Scissors, SlidersHorizontal, Sparkles, X } from "lucide-react";

import { useI18n } from "@/i18n";
import { api, ApiError } from "@/lib/api";
import { cn, formatDurationMs } from "@/lib/format";
import { toast } from "@/store/useToastStore";
import type { Clip, SliceMode } from "@/types/api";

const NUDGE_SECONDS = [-5, -3, -1, 1, 3, 5] as const;

function parseTimecodeToMs(raw: string): number | null {
  const text = raw.trim();
  if (!text) return null;

  // Support plain numeric seconds (e.g. "80", "80.5", "12.25")
  if (/^\d+(?:\.\d+)?$/.test(text)) {
    const sec = Number(text);
    if (!Number.isFinite(sec) || sec < 0) return null;
    return Math.round(sec * 1000);
  }

  // Support MM:SS(.ms) or HH:MM:SS(.ms)
  const parts = text.split(":");
  if (parts.length !== 2 && parts.length !== 3) return null;

  if (parts.length === 2) {
    if (!/^\d+$/.test(parts[0]) || !/^\d+(?:\.\d+)?$/.test(parts[1])) return null;
    const mins = Number(parts[0]);
    const secs = Number(parts[1]);
    if (!Number.isFinite(mins) || !Number.isFinite(secs) || mins < 0 || secs < 0) return null;
    return Math.round((mins * 60 + secs) * 1000);
  }

  if (
    !/^\d+$/.test(parts[0]) ||
    !/^\d+$/.test(parts[1]) ||
    !/^\d+(?:\.\d+)?$/.test(parts[2])
  ) {
    return null;
  }
  const hours = Number(parts[0]);
  const mins = Number(parts[1]);
  const secs = Number(parts[2]);
  if (
    !Number.isFinite(hours) ||
    !Number.isFinite(mins) ||
    !Number.isFinite(secs) ||
    hours < 0 ||
    mins < 0 ||
    secs < 0
  ) {
    return null;
  }
  return Math.round((hours * 3600 + mins * 60 + secs) * 1000);
}

function formatEditableTimecode(ms: number): string {
  const safeMs = Math.max(0, Math.round(ms));
  const remMs = safeMs % 1000;
  const base = formatDurationMs(safeMs);
  if (remMs === 0) return base;
  const tenths = Math.round(remMs / 100);
  if (tenths === 10) {
    return formatDurationMs(safeMs + (1000 - remMs));
  }
  return `${base}.${tenths}`;
}

export interface RecutModalProps {
  clip: Clip | null;
  sessionDurationMs: number;
  onClose: () => void;
  onSuccess: (clip: Clip, createdNew: boolean) => Promise<void> | void;
}

export function RecutModal({
  clip,
  sessionDurationMs,
  onClose,
  onSuccess,
}: RecutModalProps) {
  const { t } = useI18n();
  const [startMs, setStartMs] = useState(0);
  const [endMs, setEndMs] = useState(0);
  const [startText, setStartText] = useState("00:00:00");
  const [endText, setEndText] = useState("00:00:00");
  const [mode, setMode] = useState<SliceMode>("copy");
  const [replaceOriginal, setReplaceOriginal] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const maxMs = clip ? Math.max(sessionDurationMs, clip.end_ms, 0) : 0;

  useEffect(() => {
    if (!clip) return;
    setStartMs(clip.start_ms);
    setEndMs(clip.end_ms);
    setStartText(formatEditableTimecode(clip.start_ms));
    setEndText(formatEditableTimecode(clip.end_ms));
    setMode(clip.mode);
    setReplaceOriginal(false);
    setError(null);
    setSubmitting(false);
  }, [clip]);

  useEffect(() => {
    if (!clip) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape" && !submitting) {
        e.preventDefault();
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [clip, submitting, onClose]);

  if (!clip) return null;

  const clampMs = (value: number) => Math.max(0, Math.min(maxMs, Math.round(value)));

  const applyStartMs = (next: number) => {
    const clamped = clampMs(next);
    setStartMs(clamped);
    setStartText(formatEditableTimecode(clamped));
    setError(null);
  };

  const applyEndMs = (next: number) => {
    const clamped = clampMs(next);
    setEndMs(clamped);
    setEndText(formatEditableTimecode(clamped));
    setError(null);
  };

  const commitStartText = (): number => {
    const parsed = parseTimecodeToMs(startText);
    if (parsed === null) {
      setStartText(formatEditableTimecode(startMs));
      return startMs;
    }
    const clamped = clampMs(parsed);
    setStartMs(clamped);
    setStartText(formatEditableTimecode(clamped));
    return clamped;
  };

  const commitEndText = (): number => {
    const parsed = parseTimecodeToMs(endText);
    if (parsed === null) {
      setEndText(formatEditableTimecode(endMs));
      return endMs;
    }
    const clamped = clampMs(parsed);
    setEndMs(clamped);
    setEndText(formatEditableTimecode(clamped));
    return clamped;
  };

  const handleStartInputChange = (value: string) => {
    setStartText(value);
    setError(null);
    const parsed = parseTimecodeToMs(value);
    if (parsed !== null) {
      setStartMs(clampMs(parsed));
    }
  };

  const handleEndInputChange = (value: string) => {
    setEndText(value);
    setError(null);
    const parsed = parseTimecodeToMs(value);
    if (parsed !== null) {
      setEndMs(clampMs(parsed));
    }
  };

  const nextDurationMs = endMs - startMs;
  const durationValid = nextDurationMs >= 1000;
  const displayTitle = clip.title || clip.file_name;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (submitting) return;

    const finalStart = commitStartText();
    const finalEnd = commitEndText();
    if (finalEnd - finalStart < 1000) {
      setError(t("recut.minDurationError"));
      return;
    }

    const createNew = !replaceOriginal;
    setSubmitting(true);
    setError(null);
    try {
      const result = await api.clips.recut(clip.id, {
        start_ms: finalStart,
        end_ms: finalEnd,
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
      setSubmitting(false);
    }
  };

  const seqText = String(clip.seq_no).padStart(3, "0");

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
        className="w-full max-w-xl overflow-hidden rounded-2xl border border-line bg-surface-panel shadow-2xl"
      >
        {/* Header */}
        <div className="flex items-center justify-between gap-3 border-b border-line px-5 py-3.5">
          <div className="flex min-w-0 items-center gap-2">
            <SlidersHorizontal className="h-4 w-4 shrink-0 text-accent" />
            <h3 className="truncate text-[14.5px] font-semibold text-ink">
              {t("recut.title", { seq: seqText })}
            </h3>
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

        <form onSubmit={(e) => void handleSubmit(e)} className="space-y-4 p-5">
          {/* Original range & session duration summary */}
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-line bg-surface-elevated px-3.5 py-2.5 text-[12px]">
            <div className="min-w-0">
              <div className="truncate font-medium text-ink" title={displayTitle}>
                {displayTitle}
              </div>
              <div className="mt-0.5 flex flex-wrap items-center gap-1.5 font-mono text-[11.5px] tabular-nums text-ink-muted">
                <span>
                  {t("recut.originalRange", {
                    start: formatDurationMs(clip.start_ms),
                    end: formatDurationMs(clip.end_ms),
                  })}
                </span>
                <span>·</span>
                <span>
                  {t("recut.originalDuration", { duration: formatDurationMs(clip.duration_ms) })}
                </span>
              </div>
            </div>
            <div className="shrink-0 rounded-lg border border-line bg-white px-2.5 py-1 font-mono text-[11.5px] tabular-nums text-ink-secondary">
              {t("recut.sessionDuration", { duration: formatDurationMs(maxMs) })}
            </div>
          </div>

          {/* Start point editor */}
          <div className="rounded-xl border border-line bg-surface-elevated/50 p-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <label
                htmlFor="recut-start-input"
                className="text-[12.5px] font-semibold text-ink"
              >
                {t("recut.startTime")}
              </label>
              <span className="font-mono text-[11.5px] tabular-nums text-ink-muted">
                {t("recut.seconds", { sec: (startMs / 1000).toFixed(1) })}
              </span>
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <input
                id="recut-start-input"
                data-testid="input-recut-start"
                type="text"
                value={startText}
                onChange={(e) => handleStartInputChange(e.target.value)}
                onBlur={commitStartText}
                placeholder={t("recut.timePlaceholder")}
                className="h-8 w-36 rounded-lg border border-line bg-white px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent"
              />
              <div className="flex flex-wrap items-center gap-1">
                {NUDGE_SECONDS.map((sec) => (
                  <button
                    key={sec}
                    type="button"
                    data-testid={`btn-recut-start-${sec > 0 ? `plus-${sec}` : `minus-${Math.abs(sec)}`}`}
                    onClick={() => applyStartMs(startMs + sec * 1000)}
                    className="h-8 rounded-md border border-line bg-white px-2 font-mono text-[11.5px] font-medium tabular-nums text-ink-secondary transition-colors hover:border-line-strong hover:bg-surface-muted hover:text-ink"
                  >
                    {sec > 0 ? `+${sec}s` : `${sec}s`}
                  </button>
                ))}
              </div>
            </div>
          </div>

          {/* End point editor */}
          <div className="rounded-xl border border-line bg-surface-elevated/50 p-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <label
                htmlFor="recut-end-input"
                className="text-[12.5px] font-semibold text-ink"
              >
                {t("recut.endTime")}
              </label>
              <span className="font-mono text-[11.5px] tabular-nums text-ink-muted">
                {t("recut.seconds", { sec: (endMs / 1000).toFixed(1) })}
              </span>
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <input
                id="recut-end-input"
                data-testid="input-recut-end"
                type="text"
                value={endText}
                onChange={(e) => handleEndInputChange(e.target.value)}
                onBlur={commitEndText}
                placeholder={t("recut.timePlaceholder")}
                className="h-8 w-36 rounded-lg border border-line bg-white px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent"
              />
              <div className="flex flex-wrap items-center gap-1">
                {NUDGE_SECONDS.map((sec) => (
                  <button
                    key={sec}
                    type="button"
                    data-testid={`btn-recut-end-${sec > 0 ? `plus-${sec}` : `minus-${Math.abs(sec)}`}`}
                    onClick={() => applyEndMs(endMs + sec * 1000)}
                    className="h-8 rounded-md border border-line bg-white px-2 font-mono text-[11.5px] font-medium tabular-nums text-ink-secondary transition-colors hover:border-line-strong hover:bg-surface-muted hover:text-ink"
                  >
                    {sec > 0 ? `+${sec}s` : `${sec}s`}
                  </button>
                ))}
              </div>
            </div>
          </div>

          {/* Live recut duration preview */}
          <div
            className={cn(
              "flex items-center justify-between rounded-xl border px-3.5 py-2 text-[12px]",
              durationValid
                ? "border-emerald-200 bg-emerald-50/70 text-emerald-900"
                : "border-red-200 bg-red-50 text-red-700"
            )}
          >
            <span className="inline-flex items-center gap-1.5 font-medium">
              <Clock className="h-3.5 w-3.5" />
              <span>
                {t("recut.newRange", {
                  start: formatEditableTimecode(startMs),
                  end: formatEditableTimecode(endMs),
                })}
              </span>
            </span>
            <span className="font-mono font-semibold tabular-nums" data-testid="recut-duration">
              {durationValid
                ? t("recut.newDuration", {
                    formatted: formatEditableTimecode(nextDurationMs),
                    sec: (nextDurationMs / 1000).toFixed(1),
                  })
                : t("recut.minDurationError")}
            </span>
          </div>

          {/* Slice mode selection */}
          <div>
            <span className="block text-[12.5px] font-medium text-ink">{t("recut.modeLabel")}</span>
            <div className="mt-1.5 grid grid-cols-2 gap-2.5">
              <button
                type="button"
                data-testid="btn-recut-mode-copy"
                onClick={() => setMode("copy")}
                className={cn(
                  "rounded-xl border p-3 text-left transition-colors",
                  mode === "copy"
                    ? "border-zinc-900 bg-zinc-900 text-white"
                    : "border-line bg-surface-elevated hover:border-line-strong"
                )}
              >
                <div className="flex items-center gap-1.5 text-[12.5px] font-semibold">
                  <Scissors className="h-3.5 w-3.5" />
                  <span>{t("clip.mode.fast")}</span>
                </div>
                <p
                  className={cn(
                    "mt-1 text-[11px] leading-relaxed",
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
                  "rounded-xl border p-3 text-left transition-colors",
                  mode === "smart_cut"
                    ? "border-indigo-700 bg-indigo-700 text-white"
                    : "border-line bg-surface-elevated hover:border-line-strong"
                )}
              >
                <div className="flex items-center gap-1.5 text-[12.5px] font-semibold">
                  <Sparkles className="h-3.5 w-3.5" />
                  <span>{t("clip.mode.precise")}</span>
                </div>
                <p
                  className={cn(
                    "mt-1 text-[11px] leading-relaxed",
                    mode === "smart_cut" ? "text-indigo-100" : "text-ink-muted"
                  )}
                >
                  {t("recut.modePreciseDesc")}
                </p>
              </button>
            </div>
          </div>

          {/* Replace original checkbox (default off -> saves as new clip) */}
          <label className="flex cursor-pointer items-center justify-between rounded-xl border border-line bg-surface-elevated/60 px-3.5 py-2.5">
            <div>
              <div className="text-[12.5px] font-medium text-ink">
                {t("recut.replaceOriginal")}
              </div>
              <div className="text-[11.5px] text-ink-muted">{t("recut.replaceOriginalDesc")}</div>
            </div>
            <input
              type="checkbox"
              data-testid="checkbox-recut-replace-original"
              checked={replaceOriginal}
              onChange={(e) => setReplaceOriginal(e.target.checked)}
              className="h-4 w-4 accent-red-600"
            />
          </label>

          {error ? (
            <div className="flex items-center gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">
              <AlertCircle className="h-4 w-4 shrink-0" />
              <span>{error}</span>
            </div>
          ) : null}

          {/* Footer actions */}
          <div className="flex items-center justify-end gap-2 border-t border-line pt-3">
            <button
              type="button"
              disabled={submitting}
              onClick={onClose}
              className="inline-flex h-9 items-center rounded-lg border border-line bg-white px-3.5 text-[12.5px] font-medium text-ink-secondary transition-colors hover:bg-surface-elevated hover:text-ink disabled:opacity-50"
            >
              {t("common.cancel")}
            </button>
            <button
              type="submit"
              data-testid="btn-submit-recut"
              disabled={submitting || !durationValid}
              className={cn(
                "inline-flex h-9 items-center gap-1.5 rounded-lg px-4 text-[12.5px] font-medium text-white shadow-sm transition-colors disabled:cursor-not-allowed disabled:opacity-50",
                replaceOriginal
                  ? "bg-red-600 hover:bg-red-700"
                  : "bg-zinc-900 hover:bg-zinc-800"
              )}
            >
              {submitting ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Scissors className="h-3.5 w-3.5" />
              )}
              <span>{replaceOriginal ? t("recut.replaceOriginal") : t("recut.saveAsNew")}</span>
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
