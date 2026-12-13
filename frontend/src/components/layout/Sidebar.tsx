import {
  Clapperboard,
  FolderKanban,
  PanelLeftClose,
  PanelLeftOpen,
  Settings,
} from "lucide-react";

import { cn } from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";

export type NavTab = "studio" | "library" | "settings";

interface SidebarProps {
  activeTab: NavTab;
  onSelectTab: (tab: NavTab) => void;
  collapsed: boolean;
  onToggleCollapse: () => void;
}

const PRIMARY_ITEMS: ReadonlyArray<{
  id: NavTab;
  label: string;
  icon: typeof Clapperboard;
}> = [
  { id: "studio", label: "录制工作台", icon: Clapperboard },
  { id: "library", label: "素材与场次库", icon: FolderKanban },
];

export function Sidebar({
  activeTab,
  onSelectTab,
  collapsed,
  onToggleCollapse,
}: SidebarProps) {
  const wsConnected = useRecorderStore((s) => s.wsConnected);
  const mode = useRecorderStore((s) => s.mode);
  const connectionState = useRecorderStore((s) => s.connection_state);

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
          <div className="flex min-w-0 items-center gap-2">
            <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-zinc-900 text-white shadow-sm">
              <Clapperboard className="h-4 w-4" />
            </div>
            <div className="min-w-0 leading-tight">
              <div className="flex items-center gap-1.5">
                <span className="truncate text-[13.5px] font-semibold tracking-tight text-ink">
                  LiveCut
                </span>
                {mode === "sim" ? (
                  <span className="rounded bg-amber-100 px-1 py-0.5 font-mono text-[9.5px] font-semibold uppercase text-amber-800">
                    SIM
                  </span>
                ) : null}
              </div>
              <div className="truncate text-[10.5px] text-ink-muted">原画录制 · 切片</div>
            </div>
          </div>
        ) : null}
        <button
          type="button"
          onClick={onToggleCollapse}
          data-testid="btn-sidebar-toggle"
          title={collapsed ? "展开侧栏" : "收起侧栏"}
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
      <nav className="flex-1 space-y-1 p-2" aria-label="主导航">
        {PRIMARY_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = activeTab === item.id;
          const showLiveDot = item.id === "studio" && connectionState === "previewing";

          return (
            <button
              key={item.id}
              type="button"
              data-testid={`nav-${item.id}`}
              onClick={() => onSelectTab(item.id)}
              title={collapsed ? item.label : undefined}
              className={cn(
                "relative flex w-full items-center rounded-lg text-[13px] font-medium transition-colors",
                collapsed ? "h-9 justify-center px-0" : "h-9 gap-2.5 px-2.5",
                active
                  ? "bg-zinc-900 text-white shadow-sm"
                  : "text-ink-secondary hover:bg-surface-muted hover:text-ink"
              )}
            >
              <Icon className="h-[16px] w-[16px] shrink-0" />
              {!collapsed ? <span className="truncate">{item.label}</span> : null}
              {showLiveDot ? (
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

      {/* Bottom fixed Settings & WS indicator */}
      <div className="border-t border-line p-2 space-y-1.5">
        <button
          type="button"
          data-testid="nav-settings"
          onClick={() => onSelectTab("settings")}
          title={collapsed ? "设置" : undefined}
          className={cn(
            "flex w-full items-center rounded-lg text-[13px] font-medium transition-colors",
            collapsed ? "h-9 justify-center px-0" : "h-9 gap-2.5 px-2.5",
            activeTab === "settings"
              ? "bg-zinc-900 text-white shadow-sm"
              : "text-ink-secondary hover:bg-surface-muted hover:text-ink"
          )}
        >
          <Settings className="h-[16px] w-[16px] shrink-0" />
          {!collapsed ? <span className="truncate">设置</span> : null}
        </button>

        <div
          title={wsConnected ? "本地引擎已连接" : "正在连接本地引擎…"}
          className={cn(
            "flex items-center rounded-md py-1 text-[11px] text-ink-muted",
            collapsed ? "justify-center px-0" : "gap-2 px-2.5"
          )}
        >
          <span
            className={cn(
              "h-2 w-2 shrink-0 rounded-full",
              wsConnected ? "bg-emerald-500" : "animate-pulse bg-amber-400"
            )}
          />
          {!collapsed ? (
            <span className="truncate">
              {wsConnected ? "引擎在线" : "重连引擎中…"}
            </span>
          ) : null}
        </div>
      </div>
    </aside>
  );
}
