import {
  Clapperboard,
  FolderKanban,
  Settings,
} from "lucide-react";

import { useI18n, type I18nKey } from "@/i18n";
import { cn, formatDurationMs } from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";

export type NavTab = "studio" | "library" | "settings";

interface SidebarProps {
  activeTab: NavTab;
  onSelectTab: (tab: NavTab) => void;
  collapsed: boolean;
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
}: SidebarProps) {
  const { t } = useI18n();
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

      {/* Bottom fixed Settings */}
      <div className="border-t border-line p-2">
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
