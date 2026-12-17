import {
  ArrowUpCircle,
  Clapperboard,
  FolderKanban,
  PanelLeftClose,
  PanelLeftOpen,
  Settings,
} from "lucide-react";

import { BrandLogo } from "@/components/ui/BrandLogo";
import { useI18n, type I18nKey } from "@/i18n";
import { cn, formatDurationMs } from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";

export type NavTab = "studio" | "library" | "settings";

export interface SidebarUpdateBadge {
  kind: "ready" | "downloading" | "available";
  title: string;
}

interface SidebarProps {
  activeTab: NavTab;
  onSelectTab: (tab: NavTab) => void;
  collapsed: boolean;
  onToggleCollapse: () => void;
  updateBadge?: SidebarUpdateBadge | null;
  onOpenUpdateModal?: () => void;
}

const PRIMARY_ITEMS: ReadonlyArray<{
  id: NavTab;
  labelKey: I18nKey;
  shortcut: string;
  icon: typeof Clapperboard;
}> = [
  { id: "studio", labelKey: "sidebar.nav.studio", shortcut: "⌘1", icon: Clapperboard },
  { id: "library", labelKey: "sidebar.nav.library", shortcut: "⌘2", icon: FolderKanban },
];

export function Sidebar({
  activeTab,
  onSelectTab,
  collapsed,
  onToggleCollapse,
  updateBadge,
  onOpenUpdateModal,
}: SidebarProps) {
  const { t } = useI18n();
  const mode = useRecorderStore((s) => s.mode);
  const connectionState = useRecorderStore((s) => s.connection_state);
  const recordState = useRecorderStore((s) => s.record_state);
  const elapsedMs = useRecorderStore((s) => s.elapsed_ms);
  const isRecording = recordState === "recording";

  return (
    <aside
      data-testid="sidebar"
      className={cn(
        "flex h-full shrink-0 flex-col border-r border-line bg-surface-panel transition-[width] duration-200 ease-out select-none",
        collapsed ? "w-[56px]" : "w-[188px]"
      )}
    >
      {/* Brand header */}
      <div
        className={cn(
          "flex h-[52px] shrink-0 items-center border-b border-line",
          collapsed ? "justify-center px-2" : "justify-between px-3"
        )}
      >
        {!collapsed ? (
          <div className="flex min-w-0 items-center gap-2.5">
            <BrandLogo className="h-7 w-7" />
            <div className="flex min-w-0 items-center gap-1.5">
              <span className="truncate text-[14px] font-semibold tracking-tight text-ink">
                LiveCut
              </span>
              {mode === "sim" ? (
                <span className="rounded bg-amber-100 px-1 py-0.5 font-mono text-[9.5px] font-semibold uppercase text-amber-800">
                  SIM
                </span>
              ) : null}
            </div>
          </div>
        ) : null}
        <button
          type="button"
          onClick={onToggleCollapse}
          data-testid="btn-sidebar-toggle"
          title={collapsed ? t("sidebar.expand") : t("sidebar.collapse")}
          className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-ink-secondary transition-colors hover:bg-surface-muted hover:text-ink"
        >
          {collapsed ? (
            <PanelLeftOpen className="h-4 w-4" />
          ) : (
            <PanelLeftClose className="h-4 w-4" />
          )}
        </button>
      </div>

      {/* Main navigation */}
      <nav className="flex-1 space-y-1 p-2" aria-label={t("sidebar.navAriaLabel")}>
        {PRIMARY_ITEMS.map((item) => {
          const Icon = item.icon;
          const label = t(item.labelKey);
          const active = activeTab === item.id;
          const showRecordingStatus = item.id === "studio" && isRecording;
          const showLiveDot =
            item.id === "studio" && !isRecording && connectionState === "previewing";
          const itemTitle = showRecordingStatus
            ? t("sidebar.recordingTooltip", {
                duration: formatDurationMs(elapsedMs),
                shortcut: item.shortcut,
              })
            : `${label} (${item.shortcut})`;

          return (
            <button
              key={item.id}
              type="button"
              data-testid={`nav-${item.id}`}
              onClick={() => onSelectTab(item.id)}
              title={itemTitle}
              className={cn(
                "relative flex w-full items-center rounded-lg text-[13px] font-medium transition-colors",
                collapsed ? "h-9 justify-center px-0" : "h-9 gap-2.5 px-2.5",
                active
                  ? "bg-zinc-900 text-white shadow-sm"
                  : "text-ink-secondary hover:bg-surface-muted hover:text-ink"
              )}
            >
              <Icon className="h-[16px] w-[16px] shrink-0" />
              {!collapsed ? <span className="truncate">{label}</span> : null}
              {showRecordingStatus ? (
                collapsed ? (
                  <span
                    data-testid="sidebar-recording-indicator"
                    className="absolute right-1.5 top-1.5 h-2 w-2 rounded-full bg-red-500 animate-pulse"
                  />
                ) : (
                  <span
                    data-testid="sidebar-recording-indicator"
                    className={cn(
                      "ml-auto inline-flex shrink-0 items-center gap-1.5 font-mono text-[11px] font-semibold tabular-nums",
                      active ? "text-red-400" : "text-red-600"
                    )}
                  >
                    <span className="h-2 w-2 shrink-0 rounded-full bg-red-500 animate-pulse" />
                    <span>{formatDurationMs(elapsedMs)}</span>
                  </span>
                )
              ) : showLiveDot ? (
                <span
                  className={cn(
                    "h-2 w-2 shrink-0 rounded-full bg-emerald-400",
                    collapsed ? "absolute right-1.5 top-1.5" : "ml-auto"
                  )}
                />
              ) : null}
            </button>
          );
        })}
      </nav>

      {/* Bottom fixed Update CTA + Settings */}
      <div className="space-y-1 border-t border-line p-2">
        {updateBadge ? (
          <button
            type="button"
            data-testid="sidebar-update-badge"
            onClick={() => onOpenUpdateModal?.()}
            title={updateBadge.title}
            className={cn(
              "relative flex w-full items-center rounded-lg border text-[12.5px] font-medium transition-colors",
              collapsed ? "h-9 justify-center px-0" : "h-9 gap-1.5 px-2",
              updateBadge.kind === "ready"
                ? "border-emerald-200 bg-emerald-50 text-emerald-800 hover:bg-emerald-100"
                : updateBadge.kind === "downloading"
                  ? "border-sky-200 bg-sky-50 text-sky-800 hover:bg-sky-100"
                  : "border-emerald-200 bg-emerald-50/70 text-emerald-800 hover:bg-emerald-100"
            )}
          >
            <ArrowUpCircle className="h-[16px] w-[16px] shrink-0" />
            {!collapsed ? (
              <>
                <span className="truncate">{t("sidebar.update.cta")}</span>
                <span
                  className={cn(
                    "ml-auto inline-flex shrink-0 items-center gap-1 rounded-full px-1.5 py-0.5 text-[10px] font-medium",
                    updateBadge.kind === "downloading"
                      ? "bg-sky-100 text-sky-700"
                      : "bg-emerald-100 text-emerald-700"
                  )}
                >
                  <span
                    className={cn(
                      "h-1.5 w-1.5 rounded-full",
                      updateBadge.kind === "downloading"
                        ? "animate-pulse bg-sky-500"
                        : "bg-emerald-500"
                    )}
                  />
                  <span>
                    {updateBadge.kind === "ready"
                      ? t("sidebar.update.ready")
                      : updateBadge.kind === "downloading"
                        ? t("sidebar.update.downloading")
                        : t("sidebar.update.new")}
                  </span>
                </span>
              </>
            ) : (
              <span
                className={cn(
                  "absolute right-1.5 top-1.5 h-2 w-2 rounded-full",
                  updateBadge.kind === "downloading"
                    ? "animate-pulse bg-sky-500"
                    : "bg-emerald-500"
                )}
              />
            )}
          </button>
        ) : null}

        <button
          type="button"
          data-testid="nav-settings"
          onClick={() => onSelectTab("settings")}
          title={`${t("sidebar.nav.settings")} (⌘3)`}
          className={cn(
            "relative flex w-full items-center rounded-lg text-[13px] font-medium transition-colors",
            collapsed ? "h-9 justify-center px-0" : "h-9 gap-2.5 px-2.5",
            activeTab === "settings"
              ? "bg-zinc-900 text-white shadow-sm"
              : "text-ink-secondary hover:bg-surface-muted hover:text-ink"
          )}
        >
          <Settings className="h-[16px] w-[16px] shrink-0" />
          {!collapsed ? <span className="truncate">{t("sidebar.nav.settings")}</span> : null}
        </button>
      </div>
    </aside>
  );
}
