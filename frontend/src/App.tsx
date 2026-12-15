import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Clapperboard, Loader2, RefreshCw } from "lucide-react";

import { Sidebar, type NavTab, type SidebarUpdateBadge } from "@/components/layout/Sidebar";
import { ToastViewport } from "@/components/ui/ToastViewport";
import { ACTIVE_UPDATE_STATES, UpdateModal } from "@/components/update/UpdateModal";
import { api } from "@/lib/api";
import { consoleWs } from "@/lib/ws";
import { LibraryPage } from "@/pages/Library/LibraryPage";
import { SettingsPage } from "@/pages/Settings/SettingsPage";
import { SetupWizard } from "@/pages/Setup/SetupWizard";
import { StudioPage } from "@/pages/Studio/StudioPage";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";
import type { SetupStatus } from "@/types/api";

const SIDEBAR_COLLAPSED_KEY = "livecut.sidebarCollapsed";

export function App() {
  const queryClient = useQueryClient();
  const [activeTab, setActiveTab] = useState<NavTab>("studio");
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "true";
    } catch {
      return false;
    }
  });
  const [manualWizardOpen, setManualWizardOpen] = useState(false);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);

  useEffect(() => {
    try {
      window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, String(sidebarCollapsed));
    } catch {
      // ignore storage errors
    }
  }, [sidebarCollapsed]);

  const setupQuery = useQuery({
    queryKey: ["setup-status"],
    queryFn: () => api.setup.status(),
  });

  const updateStatusQuery = useQuery({
    queryKey: ["app-update-status"],
    queryFn: () => api.app.updateStatus(),
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      return state && ACTIVE_UPDATE_STATES.has(state) ? 800 : false;
    },
  });

  const isUpdateRestarting = updateStatusQuery.data?.state === "restarting";
  useEffect(() => {
    if (!isUpdateRestarting) return;
    let cancelled = false;
    let pollTimer: number | null = null;

    const probeHealth = async () => {
      if (cancelled) return;
      try {
        const res = await fetch("/api/health", { cache: "no-store" });
        if (!cancelled && res.ok) {
          window.location.reload();
          return;
        }
      } catch {
        // Backend is restarting; wait for the relaunched process to come back up.
      }
      if (!cancelled) {
        pollTimer = window.setTimeout(() => {
          void probeHealth();
        }, 1500);
      }
    };

    const initialTimer = window.setTimeout(() => {
      void probeHealth();
    }, 4000);

    return () => {
      cancelled = true;
      window.clearTimeout(initialTimer);
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
      }
    };
  }, [isUpdateRestarting]);

  useEffect(() => {
    let cancelled = false;

    // Bootstrap initial snapshot & disk warning threshold before first WS frame if needed.
    void api.session
      .snapshot()
      .then((snap) => {
        if (!cancelled && !useRecorderStore.getState().hydrated) {
          useRecorderStore.getState().applySnapshot(snap);
        }
      })
      .catch(() => undefined);

    void api.settings
      .get()
      .then((settings) => {
        if (!cancelled) {
          useRecorderStore.getState().setDiskWarnGb(settings.disk_warn_gb);
        }
      })
      .catch(() => undefined);

    const unsubscribeMaster = consoleWs.onMasterUpdated((ev) => {
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["session-detail", ev.session_id] });

      if (ev.master_export_status === "ready") {
        toast.success("整场录像已导出，可在「素材库」播放");
      } else if (ev.master_export_status === "failed") {
        toast.error(
          ev.master_export_error
            ? `整场录像导出失败：${ev.master_export_error}`
            : "整场录像导出失败"
        );
      }
    });

    const unsubscribeSubtitle = consoleWs.onSubtitleUpdated((ev) => {
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["session-detail", ev.session_id] });
      void queryClient.invalidateQueries({
        queryKey: ["subtitles", ev.target_kind, ev.target_id],
      });

      const targetLabel = ev.target_kind === "session" ? "整场字幕" : "切片字幕";
      if (ev.subtitle_status === "ready") {
        toast.success(ev.target_kind === "session" ? "整场字幕已生成" : "切片字幕已生成");
      } else if (ev.subtitle_status === "failed") {
        toast.error(
          ev.subtitle_error
            ? `${targetLabel}生成失败：${ev.subtitle_error}`
            : `${targetLabel}生成失败`
        );
      }
    });

    const unsubscribeModelDownload = consoleWs.onModelDownloadUpdated((ev) => {
      queryClient.setQueryData(["asr-models-status"], ev);
      queryClient.setQueryData<SetupStatus>(["setup-status"], (prev) =>
        prev ? { ...prev, asr_models: ev } : prev
      );

      if (ev.download_state === "ready") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
        toast.success("自动字幕组件已就绪");
      } else if (ev.download_state === "failed") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
        toast.error(
          ev.error ? `自动字幕组件下载失败：${ev.error}` : "自动字幕组件下载失败"
        );
      }
    });

    const unsubscribeBrowserInstall = consoleWs.onBrowserInstallUpdated((ev) => {
      queryClient.setQueryData<SetupStatus>(["setup-status"], (prev) => {
        if (!prev) return prev;
        const requiredReady =
          prev.ffmpeg.ok && prev.ffprobe.ok && (ev.ready || prev.mode === "sim");
        return {
          ...prev,
          browser: ev,
          required_ready: requiredReady,
          needs_setup: !prev.setup_completed || !requiredReady,
        };
      });

      if (ev.install_state === "ready") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
        toast.success(
          ev.browser_name
            ? `已就绪，将使用 ${ev.browser_name} 读取直播间`
            : "直播间读取组件已就绪"
        );
      } else if (ev.install_state === "failed") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
        toast.error(
          ev.error ? `直播间读取组件安装失败：${ev.error}` : "直播间读取组件安装失败"
        );
      } else if (ev.install_state === "cancelled") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
      }
    });

    const unsubscribeAppUpdate = consoleWs.onAppUpdateProgress((ev) => {
      queryClient.setQueryData(["app-update-status"], ev);
    });

    consoleWs.start();
    return () => {
      cancelled = true;
      unsubscribeMaster();
      unsubscribeSubtitle();
      unsubscribeModelDownload();
      unsubscribeBrowserInstall();
      unsubscribeAppUpdate();
      consoleWs.stop();
    };
  }, [queryClient]);

  // Standard macOS desktop shortcuts:
  // Cmd+W close standalone window (keeps backend running in menu bar),
  // Cmd+, open Settings, Cmd+1/2/3 switch main tabs, Cmd+B / Cmd+\ toggle sidebar.
  useEffect(() => {
    const isEditable = (target: EventTarget | null): boolean => {
      if (!(target instanceof HTMLElement)) return false;
      const tag = target.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
      return target.isContentEditable;
    };

    const handleDesktopShortcut = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (!e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;

      const key = e.key.toLowerCase();

      if (key === "w") {
        e.preventDefault();
        window.close();
        // Fallback for Chrome --app windows where window.close() may be ignored:
        // asks local LiveCut desktop launcher to close its dedicated UI window only.
        window.setTimeout(() => {
          if (!window.closed) {
            void api.app.closeWindow().catch(() => undefined);
          }
        }, 120);
        return;
      }

      if (key === ",") {
        e.preventDefault();
        setManualWizardOpen(false);
        setActiveTab("settings");
        return;
      }

      if (key === "1") {
        e.preventDefault();
        setManualWizardOpen(false);
        setActiveTab("studio");
        return;
      }

      if (key === "2") {
        e.preventDefault();
        setManualWizardOpen(false);
        setActiveTab("library");
        return;
      }

      if (key === "3") {
        e.preventDefault();
        setManualWizardOpen(false);
        setActiveTab("settings");
        return;
      }

      if ((key === "b" || key === "\\") && !isEditable(e.target)) {
        e.preventDefault();
        setSidebarCollapsed((prev) => !prev);
      }
    };

    window.addEventListener("keydown", handleDesktopShortcut);
    return () => window.removeEventListener("keydown", handleDesktopShortcut);
  }, []);

  if (setupQuery.isLoading && !setupQuery.data) {
    return (
      <div
        data-testid="app-env-checking"
        className="flex h-screen w-screen flex-col items-center justify-center bg-surface-app px-6 text-ink"
      >
        <div className="flex flex-col items-center gap-3">
          <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-zinc-900 text-white shadow-sm">
            <Clapperboard className="h-5 w-5" />
          </div>
          <div className="flex items-center gap-2 text-[13.5px] font-medium text-ink-secondary">
            <Loader2 className="h-4 w-4 animate-spin text-ink" />
            <span>正在检测运行环境…</span>
          </div>
        </div>
        <ToastViewport />
      </div>
    );
  }

  if (setupQuery.isError && !setupQuery.data) {
    return (
      <div
        data-testid="app-env-error"
        className="flex h-screen w-screen flex-col items-center justify-center bg-surface-app px-6 text-ink"
      >
        <div className="w-full max-w-sm rounded-2xl border border-line bg-surface-panel p-6 text-center shadow-sm">
          <div className="mx-auto flex h-10 w-10 items-center justify-center rounded-xl bg-amber-100 text-amber-700">
            <AlertTriangle className="h-5 w-5" />
          </div>
          <h1 className="mt-3 text-[15px] font-semibold text-ink">运行环境检测失败</h1>
          <p className="mt-1 text-[12.5px] text-ink-muted">
            {setupQuery.error instanceof Error ? setupQuery.error.message : "无法连接到本地服务"}
          </p>
          <button
            type="button"
            onClick={() => void setupQuery.refetch()}
            className="mt-4 inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-4 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>重新检测</span>
          </button>
        </div>
        <ToastViewport />
      </div>
    );
  }

  if (setupQuery.data?.needs_setup || manualWizardOpen) {
    return (
      <>
        <SetupWizard
          initialStatus={setupQuery.data}
          manualOpen={manualWizardOpen}
          onDone={() => setManualWizardOpen(false)}
        />
        <ToastViewport />
      </>
    );
  }

  const updateStatus = updateStatusQuery.data;
  const updateBadge: SidebarUpdateBadge | null =
    updateStatus?.state === "ready_to_restart"
      ? {
          kind: "ready",
          title: "新版本已就绪，点击查看并重启生效",
        }
      : updateStatus?.state === "downloading" || updateStatus?.state === "verifying"
        ? {
            kind: "downloading",
            title: "正在后台下载新版本，点击查看进度",
          }
        : updateStatus?.latest_check?.has_update
          ? {
              kind: "available",
              title: `发现新版本 ${updateStatus.latest_check.latest_version ?? ""}，点击立即更新`,
            }
          : null;

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-surface-app text-ink">
      <Sidebar
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        collapsed={sidebarCollapsed}
        onToggleCollapse={() => setSidebarCollapsed((v) => !v)}
        updateBadge={updateBadge}
        onOpenUpdateModal={() => setUpdateModalOpen(true)}
      />

      <div className="min-h-0 min-w-0 flex-1 overflow-hidden">
        {activeTab === "studio" ? (
          <StudioPage />
        ) : activeTab === "library" ? (
          <LibraryPage />
        ) : (
          <SettingsPage onOpenUpdateModal={() => setUpdateModalOpen(true)} />
        )}
      </div>

      <UpdateModal
        open={updateModalOpen}
        updateStatus={updateStatus}
        onClose={() => setUpdateModalOpen(false)}
      />

      <ToastViewport />
    </div>
  );
}

export default App;
