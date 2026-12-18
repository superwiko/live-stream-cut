import { useCallback, useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, ArrowRight, Check, Loader2, RefreshCw } from "lucide-react";

import { Sidebar, type NavTab } from "@/components/layout/Sidebar";
import { BrandLogo } from "@/components/ui/BrandLogo";
import { ToastViewport } from "@/components/ui/ToastViewport";
import { ACTIVE_UPDATE_STATES, formatVersionTag, UpdateModal } from "@/components/update/UpdateModal";
import { translate, useI18n } from "@/i18n";
import { api } from "@/lib/api";
import { cn, formatDurationMs } from "@/lib/format";
import { consoleWs } from "@/lib/ws";
import { LibraryPage, type LibraryTitlebarContext } from "@/pages/Library/LibraryPage";
import { SettingsPage } from "@/pages/Settings/SettingsPage";
import { SetupWizard } from "@/pages/Setup/SetupWizard";
import { StudioPage } from "@/pages/Studio/StudioPage";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";
import type { SetupStatus } from "@/types/api";

const SIDEBAR_COLLAPSED_KEY = "livecut.sidebarCollapsed";
const CLIP_DRAWER_OPEN_KEY = "livecut.clipDrawerOpen";

export function App() {
  const { t, syncFromServerLanguage } = useI18n();
  const queryClient = useQueryClient();
  const [activeTab, setActiveTab] = useState<NavTab>("studio");
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "true";
    } catch {
      return false;
    }
  });
  const [clipDrawerOpen, setClipDrawerOpen] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(CLIP_DRAWER_OPEN_KEY) !== "false";
    } catch {
      return true;
    }
  });
  const [manualWizardOpen, setManualWizardOpen] = useState(false);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);
  const [isFullScreen, setIsFullScreen] = useState(false);
  const [settingsSavedFlash, setSettingsSavedFlash] = useState(false);
  const [libraryContext, setLibraryContext] = useState<LibraryTitlebarContext>({
    sessionsTotal: 0,
    selectedTitle: null,
  });

  const mode = useRecorderStore((s) => s.mode);
  const connectionState = useRecorderStore((s) => s.connection_state);
  const recordState = useRecorderStore((s) => s.record_state);
  const elapsedMs = useRecorderStore((s) => s.elapsed_ms);
  const roomTitle = useRecorderStore((s) => s.room_title);
  const roomId = useRecorderStore((s) => s.room_id);
  const clipCount = useRecorderStore((s) => s.clips.length);
  const isRecording = recordState === "recording";

  const hasCustomTitlebar = Boolean(window.livecutDesktop?.hasCustomTitlebar);
  const hasTrafficLights = hasCustomTitlebar && !isFullScreen;

  const handleLibraryContextChange = useCallback((ctx: LibraryTitlebarContext) => {
    setLibraryContext((prev) =>
      prev.sessionsTotal === ctx.sessionsTotal && prev.selectedTitle === ctx.selectedTitle
        ? prev
        : ctx
    );
  }, []);

  useEffect(() => {
    try {
      window.localStorage.setItem(CLIP_DRAWER_OPEN_KEY, String(clipDrawerOpen));
    } catch {
      // ignore storage errors
    }
  }, [clipDrawerOpen]);

  useEffect(() => {
    const desktop = window.livecutDesktop;
    if (!desktop?.hasCustomTitlebar) return;
    let active = true;
    void desktop.isFullScreen?.().then((val) => {
      if (active) setIsFullScreen(Boolean(val));
    });
    const unsubscribe = desktop.onFullScreenChange?.((val) => {
      setIsFullScreen(Boolean(val));
    });
    return () => {
      active = false;
      unsubscribe?.();
    };
  }, []);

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
          if (settings.ui_language) {
            syncFromServerLanguage(settings.ui_language);
          }
        }
      })
      .catch(() => undefined);

    const unsubscribeMaster = consoleWs.onMasterUpdated((ev) => {
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["session-detail", ev.session_id] });

      if (ev.master_export_status === "ready") {
        toast.success(translate("app.toast.masterReady"));
      } else if (ev.master_export_status === "failed") {
        toast.error(
          ev.master_export_error
            ? translate("app.toast.masterFailedWithReason", { error: ev.master_export_error })
            : translate("app.toast.masterFailed")
        );
      }
    });

    const unsubscribeSubtitle = consoleWs.onSubtitleUpdated((ev) => {
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      void queryClient.invalidateQueries({ queryKey: ["session-detail", ev.session_id] });
      void queryClient.invalidateQueries({
        queryKey: ["subtitles", ev.target_kind, ev.target_id],
      });

      if (ev.subtitle_status === "ready") {
        toast.success(
          ev.target_kind === "session"
            ? translate("app.toast.sessionSubtitlesReady")
            : translate("app.toast.clipSubtitlesReady")
        );
      } else if (ev.subtitle_status === "failed") {
        if (ev.target_kind === "session") {
          toast.error(
            ev.subtitle_error
              ? translate("app.toast.sessionSubtitlesFailedWithReason", {
                  error: ev.subtitle_error,
                })
              : translate("app.toast.sessionSubtitlesFailed")
          );
        } else {
          toast.error(
            ev.subtitle_error
              ? translate("app.toast.clipSubtitlesFailedWithReason", { error: ev.subtitle_error })
              : translate("app.toast.clipSubtitlesFailed")
          );
        }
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
        toast.success(translate("app.toast.asrReady"));
      } else if (ev.download_state === "failed") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
        toast.error(
          ev.error
            ? translate("app.toast.asrDownloadFailedWithReason", { error: ev.error })
            : translate("app.toast.asrDownloadFailed")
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
            ? translate("app.toast.browserReadyWithName", { name: ev.browser_name })
            : translate("app.toast.browserReady")
        );
      } else if (ev.install_state === "failed") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
        toast.error(
          ev.error
            ? translate("app.toast.browserInstallFailedWithReason", { error: ev.error })
            : translate("app.toast.browserInstallFailed")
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
  }, [queryClient, syncFromServerLanguage]);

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
      if (!e.metaKey || e.ctrlKey || e.shiftKey) return;

      const key = e.key.toLowerCase();

      // Option+Cmd+B toggles right clips drawer on Studio tab
      if (e.altKey) {
        if ((key === "b" || e.code === "KeyB") && !isEditable(e.target)) {
          e.preventDefault();
          setClipDrawerOpen((prev) => !prev);
        }
        return;
      }

      if (key === "w") {
        e.preventDefault();
        if (window.livecutDesktop?.hideWindow) {
          window.livecutDesktop.hideWindow();
          return;
        }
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
          <BrandLogo className="h-11 w-11" />
          <div className="flex items-center gap-2 text-[13.5px] font-medium text-ink-secondary">
            <Loader2 className="h-4 w-4 animate-spin text-ink" />
            <span>{t("app.envChecking")}</span>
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
          <h1 className="mt-3 text-[15px] font-semibold text-ink">{t("app.envErrorTitle")}</h1>
          <p className="mt-1 text-[12.5px] text-ink-muted">
            {setupQuery.error instanceof Error
              ? setupQuery.error.message
              : t("app.envErrorFallback")}
          </p>
          <button
            type="button"
            onClick={() => void setupQuery.refetch()}
            className="mt-4 inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-4 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>{t("common.recheck")}</span>
          </button>
        </div>
        <ToastViewport />
      </div>
    );
  }

  if (setupQuery.data?.needs_setup || manualWizardOpen) {
    return (
      <div className="flex h-screen w-screen flex-col overflow-hidden bg-surface-app text-ink">
        {hasCustomTitlebar ? (
          <div className="app-drag-region h-[38px] shrink-0 bg-surface-app" />
        ) : null}
        <div className="min-h-0 flex-1 overflow-y-auto">
          <SetupWizard
            initialStatus={setupQuery.data}
            manualOpen={manualWizardOpen}
            onDone={() => setManualWizardOpen(false)}
          />
        </div>
        <ToastViewport />
      </div>
    );
  }

  const updateStatus = updateStatusQuery.data;
  const updatePill =
    updateStatus?.state === "ready_to_restart"
      ? {
          kind: "ready" as const,
          label: t("titlebar.update.ready"),
          title: t("app.updateBadge.readyTitle"),
        }
      : updateStatus?.state === "verifying"
        ? {
            kind: "verifying" as const,
            label: t("titlebar.update.verifying"),
            title: t("app.updateBadge.downloadingTitle"),
          }
        : updateStatus?.state === "downloading"
          ? {
              kind: "downloading" as const,
              label: t("titlebar.update.downloading", {
                percent: Math.round(updateStatus.percent ?? 0),
              }),
              title: t("app.updateBadge.downloadingTitle"),
            }
          : updateStatus?.latest_check?.has_update
            ? {
                kind: "available" as const,
                label: updateStatus.latest_check.latest_version
                  ? t("titlebar.update.available", {
                      version: formatVersionTag(updateStatus.latest_check.latest_version),
                    })
                  : t("titlebar.update.availableGeneric"),
                title: updateStatus.latest_check.latest_version
                  ? t("app.updateBadge.availableTitle", {
                      version: updateStatus.latest_check.latest_version,
                    })
                  : t("app.updateBadge.availableTitleGeneric"),
              }
            : null;

  const activeRoomLabel = (roomTitle || roomId || "").trim();
  const isStudioConnected =
    connectionState === "previewing" || connectionState === "reconnecting";

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-surface-app text-ink">
      {/* Unified 3-zone native macOS titlebar */}
      <header
        data-testid="app-titlebar"
        className={cn(
          "app-drag-region grid h-[38px] shrink-0 select-none grid-cols-[1fr_auto_1fr] items-center gap-3 border-b border-line bg-surface-panel pr-2.5",
          hasTrafficLights ? "pl-[78px]" : "pl-2.5"
        )}
      >
        {/* Left Zone: Sidebar Toggle + SIM badge */}
        <div className="app-no-drag flex min-w-0 items-center gap-2 justify-self-start">
          <button
            type="button"
            onClick={() => setSidebarCollapsed((v) => !v)}
            data-testid="btn-sidebar-toggle"
            title={sidebarCollapsed ? t("sidebar.expand") : t("sidebar.collapse")}
            aria-label={sidebarCollapsed ? t("sidebar.expand") : t("sidebar.collapse")}
            aria-pressed={!sidebarCollapsed}
            className="inline-flex h-7 w-7 items-center justify-center rounded-full text-ink-secondary transition-colors hover:bg-surface-muted hover:text-ink active:scale-95"
          >
            <svg
              viewBox="0 0 18 18"
              fill="none"
              aria-hidden="true"
              className="h-[15px] w-[15px]"
            >
              <rect
                x="1.75"
                y="2.75"
                width="14.5"
                height="12.5"
                rx="2.5"
                stroke="currentColor"
                strokeWidth="1.5"
              />
              {!sidebarCollapsed ? (
                <path
                  d="M4.25 3.5H6.5V14.5H4.25C3.28 14.5 2.5 13.72 2.5 12.75V5.25C2.5 4.28 3.28 3.5 4.25 3.5Z"
                  fill="currentColor"
                />
              ) : null}
              <line
                x1="6.5"
                y1="2.75"
                x2="6.5"
                y2="15.25"
                stroke="currentColor"
                strokeWidth="1.5"
              />
            </svg>
          </button>

          {mode === "sim" ? (
            <span className="rounded bg-amber-100 px-1.5 py-0.5 font-mono text-[9.5px] font-semibold uppercase text-amber-800">
              SIM
            </span>
          ) : null}
        </div>

        {/* Center Zone: Cross-tab Recording Pill or Contextual Breadcrumb */}
        <div className="flex min-w-0 max-w-[46vw] items-center justify-center justify-self-center">
          {isRecording && activeTab !== "studio" ? (
            <button
              type="button"
              data-testid="titlebar-recording-pill"
              onClick={() => setActiveTab("studio")}
              title={t("titlebar.returnToStudio")}
              className="app-no-drag inline-flex max-w-full items-center gap-1.5 rounded-full border border-red-200 bg-red-50 px-2.5 py-0.5 text-[11.5px] font-medium text-red-700 transition-colors hover:bg-red-100"
            >
              <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-red-500" />
              <span className="shrink-0 font-mono font-semibold tabular-nums">
                REC {formatDurationMs(elapsedMs)}
              </span>
              {activeRoomLabel ? (
                <>
                  <span className="text-red-300">·</span>
                  <span className="truncate text-red-800">{activeRoomLabel}</span>
                </>
              ) : null}
            </button>
          ) : activeTab === "studio" ? (
            <div className="flex min-w-0 items-center gap-1.5 text-[12px]">
              {isRecording ? (
                <>
                  <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-red-500" />
                  <span className="shrink-0 font-mono font-semibold tabular-nums text-red-600">
                    REC {formatDurationMs(elapsedMs)}
                  </span>
                </>
              ) : (
                <span className="shrink-0 font-medium text-ink-secondary">
                  {t("sidebar.nav.studio")}
                </span>
              )}
              {(isRecording || isStudioConnected) && activeRoomLabel ? (
                <>
                  <span className="shrink-0 text-ink-muted/60">/</span>
                  <span className="truncate font-medium text-ink" title={activeRoomLabel}>
                    {activeRoomLabel}
                  </span>
                </>
              ) : null}
            </div>
          ) : activeTab === "library" ? (
            <div className="flex min-w-0 items-center gap-1.5 text-[12px]">
              <span className="shrink-0 font-medium text-ink-secondary">
                {t("library.title")}
              </span>
              {libraryContext.selectedTitle ? (
                <>
                  <span className="shrink-0 text-ink-muted/60">/</span>
                  <span
                    className="truncate font-medium text-ink"
                    title={libraryContext.selectedTitle}
                  >
                    {libraryContext.selectedTitle}
                  </span>
                </>
              ) : libraryContext.sessionsTotal > 0 ? (
                <span className="shrink-0 rounded bg-surface-muted px-1.5 py-0.5 font-mono text-[10.5px] tabular-nums text-ink-muted">
                  {libraryContext.sessionsTotal === 1
                    ? t("library.sessionsCountOne", { count: libraryContext.sessionsTotal })
                    : t("library.sessionsCount", { count: libraryContext.sessionsTotal })}
                </span>
              ) : null}
            </div>
          ) : (
            <div className="flex min-w-0 items-center gap-2 text-[12px]">
              <span className="font-medium text-ink">{t("settings.title")}</span>
              {settingsSavedFlash ? (
                <span
                  data-testid="indicator-settings-saved"
                  className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
                >
                  <Check className="h-3 w-3" />
                  <span>{t("settings.saved")}</span>
                </span>
              ) : null}
            </div>
          )}
        </div>

        {/* Right Zone: Update Pill + Studio Right Clip Drawer Toggle */}
        <div className="app-no-drag flex min-w-0 items-center gap-1.5 justify-self-end">
          {updatePill ? (
            <button
              type="button"
              data-testid="titlebar-update-pill"
              onClick={() => setUpdateModalOpen(true)}
              title={updatePill.title}
              className={cn(
                "inline-flex h-6 shrink-0 items-center gap-1 rounded-full px-2.5 text-[11.5px] font-medium transition-colors",
                updatePill.kind === "ready"
                  ? "bg-accent text-white shadow-sm hover:bg-accent-hover"
                  : updatePill.kind === "downloading" || updatePill.kind === "verifying"
                    ? "bg-sky-50 text-sky-700 ring-1 ring-inset ring-sky-200 hover:bg-sky-100"
                    : "bg-accent/10 text-accent ring-1 ring-inset ring-accent/25 hover:bg-accent/15"
              )}
            >
              {updatePill.kind === "downloading" || updatePill.kind === "verifying" ? (
                <Loader2 className="h-3 w-3 shrink-0 animate-spin" />
              ) : null}
              <span className="whitespace-nowrap">{updatePill.label}</span>
              {updatePill.kind === "ready" || updatePill.kind === "available" ? (
                <ArrowRight className="h-3 w-3 shrink-0" />
              ) : null}
            </button>
          ) : null}

          {activeTab === "studio" ? (
            <button
              type="button"
              onClick={() => setClipDrawerOpen((v) => !v)}
              data-testid="btn-clip-drawer-toggle"
              title={
                clipDrawerOpen
                  ? t("titlebar.toggleClipDrawer.close")
                  : t("titlebar.toggleClipDrawer.open")
              }
              aria-label={
                clipDrawerOpen
                  ? t("titlebar.toggleClipDrawer.close")
                  : t("titlebar.toggleClipDrawer.open")
              }
              aria-pressed={clipDrawerOpen}
              className={cn(
                "inline-flex h-7 items-center justify-center rounded-full text-ink-secondary transition-colors hover:bg-surface-muted hover:text-ink active:scale-95",
                !clipDrawerOpen && clipCount > 0 ? "gap-1 px-2" : "w-7"
              )}
            >
              {!clipDrawerOpen && clipCount > 0 ? (
                <span className="font-mono text-[10.5px] font-semibold tabular-nums text-ink-secondary">
                  {clipCount}
                </span>
              ) : null}
              <svg
                viewBox="0 0 18 18"
                fill="none"
                aria-hidden="true"
                className="h-[15px] w-[15px] shrink-0"
              >
                <rect
                  x="1.75"
                  y="2.75"
                  width="14.5"
                  height="12.5"
                  rx="2.5"
                  stroke="currentColor"
                  strokeWidth="1.5"
                />
                {clipDrawerOpen ? (
                  <path
                    d="M11.5 3.5H13.75C14.72 3.5 15.5 4.28 15.5 5.25V12.75C15.5 13.72 14.72 14.5 13.75 14.5H11.5V3.5Z"
                    fill="currentColor"
                  />
                ) : null}
                <line
                  x1="11.5"
                  y1="2.75"
                  x2="11.5"
                  y2="15.25"
                  stroke="currentColor"
                  strokeWidth="1.5"
                />
              </svg>
            </button>
          ) : null}
        </div>
      </header>

      <div className="flex min-h-0 flex-1 overflow-hidden">
        <Sidebar
          activeTab={activeTab}
          onSelectTab={setActiveTab}
          collapsed={sidebarCollapsed}
        />

        <div className="min-h-0 min-w-0 flex-1 overflow-hidden">
          {activeTab === "studio" ? (
            <StudioPage clipDrawerOpen={clipDrawerOpen} />
          ) : activeTab === "library" ? (
            <LibraryPage onContextChange={handleLibraryContextChange} />
          ) : (
            <SettingsPage
              onOpenUpdateModal={() => setUpdateModalOpen(true)}
              onSavedFlashChange={setSettingsSavedFlash}
            />
          )}
        </div>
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
