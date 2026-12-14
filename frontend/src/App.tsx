import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { Sidebar, type NavTab } from "@/components/layout/Sidebar";
import { ToastViewport } from "@/components/ui/ToastViewport";
import { api } from "@/lib/api";
import { consoleWs } from "@/lib/ws";
import { LibraryPage } from "@/pages/Library/LibraryPage";
import { SettingsPage } from "@/pages/Settings/SettingsPage";
import { StudioPage } from "@/pages/Studio/StudioPage";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";

export function App() {
  const queryClient = useQueryClient();
  const [activeTab, setActiveTab] = useState<NavTab>("studio");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);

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
        toast.success("整场母带 MP4 导出完成，可前往素材库回放或定位");
      } else if (ev.master_export_status === "failed") {
        toast.error(
          ev.master_export_error
            ? `整场母带 MP4 导出失败：${ev.master_export_error}`
            : "整场母带 MP4 导出失败"
        );
      }
    });

    consoleWs.start();
    return () => {
      cancelled = true;
      unsubscribeMaster();
      consoleWs.stop();
    };
  }, [queryClient]);

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-surface-app text-ink">
      <Sidebar
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        collapsed={sidebarCollapsed}
        onToggleCollapse={() => setSidebarCollapsed((v) => !v)}
      />

      <div className="min-h-0 min-w-0 flex-1 overflow-hidden">
        {activeTab === "studio" ? (
          <StudioPage />
        ) : activeTab === "library" ? (
          <LibraryPage />
        ) : (
          <SettingsPage />
        )}
      </div>

      <ToastViewport />
    </div>
  );
}

export default App;
