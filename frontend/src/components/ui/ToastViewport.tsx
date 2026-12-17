import { AlertCircle, AlertTriangle, CheckCircle2, Info, X } from "lucide-react";

import { useI18n } from "@/i18n";
import { cn } from "@/lib/format";
import { useToastStore, type ToastVariant } from "@/store/useToastStore";

const VARIANT_STYLES: Record<
  ToastVariant,
  { container: string; iconClass: string; Icon: typeof Info }
> = {
  info: {
    container: "border-zinc-200 bg-white/95 text-ink shadow-lg",
    iconClass: "text-sky-600",
    Icon: Info,
  },
  success: {
    container: "border-emerald-200 bg-emerald-50/95 text-emerald-950 shadow-lg",
    iconClass: "text-emerald-600",
    Icon: CheckCircle2,
  },
  warning: {
    container: "border-amber-200 bg-amber-50/95 text-amber-950 shadow-lg",
    iconClass: "text-amber-600",
    Icon: AlertTriangle,
  },
  error: {
    container: "border-red-200 bg-red-50/95 text-red-950 shadow-lg",
    iconClass: "text-red-600",
    Icon: AlertCircle,
  },
};

export function ToastViewport() {
  const { t } = useI18n();
  const items = useToastStore((s) => s.items);
  const dismiss = useToastStore((s) => s.dismiss);

  if (items.length === 0) return null;

  return (
    <div
      aria-live="polite"
      data-testid="toast-viewport"
      className="pointer-events-none fixed bottom-4 right-4 z-[60] flex max-w-sm flex-col gap-2"
    >
      {items.map((item) => {
        const { container, iconClass, Icon } = VARIANT_STYLES[item.variant];
        return (
          <div
            key={item.id}
            role="status"
            data-testid={`toast-${item.variant}`}
            className={cn(
              "pointer-events-auto flex items-start gap-2.5 rounded-xl border px-3.5 py-2.5 text-[12.5px] leading-snug backdrop-blur-md transition-all",
              container
            )}
          >
            <Icon className={cn("mt-0.5 h-4 w-4 shrink-0", iconClass)} />
            <span className="min-w-0 flex-1 break-words font-medium">{item.message}</span>
            <button
              type="button"
              aria-label={t("common.dismissNotification")}
              onClick={() => dismiss(item.id)}
              className="shrink-0 rounded p-0.5 opacity-60 transition-opacity hover:bg-black/5 hover:opacity-100"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        );
      })}
    </div>
  );
}
