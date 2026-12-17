import { useEffect } from "react";
import { Captions, X } from "lucide-react";

import { SubtitlePanel, type SubtitleTarget } from "@/components/video/SubtitlePanel";
import { useI18n } from "@/i18n";

export interface SubtitleViewerModalProps {
  open: boolean;
  title: string;
  subtitle?: string;
  badge?: string;
  target: SubtitleTarget | null;
  onClose: () => void;
}

export function SubtitleViewerModal({
  open,
  title,
  subtitle,
  badge,
  target,
  onClose,
}: SubtitleViewerModalProps) {
  const { t } = useI18n();
  const resolvedBadge = badge ?? t("subtitleViewer.defaultBadge");
  useEffect(() => {
    if (!open) return;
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
  }, [open, onClose]);

  if (!open || !target) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={t("subtitleViewer.ariaLabel", { title })}
      data-testid="subtitle-viewer-modal"
      onClick={onClose}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="flex h-[84vh] max-h-[840px] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-zinc-800 bg-zinc-950 text-zinc-100 shadow-2xl"
      >
        {/* Top bar */}
        <div className="flex shrink-0 items-center justify-between gap-3 border-b border-white/10 px-4 py-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="inline-flex shrink-0 items-center gap-1 rounded bg-emerald-500/20 px-1.5 py-0.5 text-[11px] font-semibold text-emerald-200">
                <Captions className="h-3 w-3" />
                <span>{resolvedBadge}</span>
              </span>
              <h3 className="truncate text-[14px] font-semibold text-white" title={title}>
                {title}
              </h3>
            </div>
            {subtitle ? (
              <p className="mt-0.5 truncate text-[11.5px] text-zinc-400">{subtitle}</p>
            ) : null}
          </div>

          <button
            type="button"
            data-testid="btn-close-subtitle-viewer"
            onClick={onClose}
            aria-label={t("subtitleViewer.closeAria")}
            className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-zinc-400 transition-colors hover:bg-white/10 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Subtitle Panel (full height) */}
        <SubtitlePanel target={target} enabled={open} className="min-h-0 flex-1" />
      </div>
    </div>
  );
}
