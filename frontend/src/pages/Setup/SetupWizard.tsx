import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  ArrowRight,
  Captions,
  CheckCircle2,
  Clapperboard,
  Download,
  FolderOpen,
  FolderSearch,
  Globe,
  HardDrive,
  Loader2,
  RefreshCw,
  X,
  XCircle,
} from "lucide-react";

import { api, ApiError } from "@/lib/api";
import { cn, formatBytes } from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";
import type { AsrModelStatus, BrowserInstallStatus, SetupStatus } from "@/types/api";

interface SetupWizardProps {
  initialStatus?: SetupStatus;
  manualOpen?: boolean;
  onDone: () => void;
}

export function SetupWizard({ initialStatus, manualOpen = false, onDone }: SetupWizardProps) {
  const queryClient = useQueryClient();
  const setDiskWarnGb = useRecorderStore((s) => s.setDiskWarnGb);

  const setupQuery = useQuery({
    queryKey: ["setup-status"],
    queryFn: () => api.setup.status(),
    initialData: initialStatus,
    refetchInterval: (query) => {
      const data = query.state.data;
      if (!data) return false;
      if (
        data.browser.install_state === "installing" ||
        data.asr_models.download_state === "downloading"
      ) {
        return 1000;
      }
      return false;
    },
  });

  const status = setupQuery.data;

  const syncBrowserStatus = (nextBrowser: BrowserInstallStatus) => {
    queryClient.setQueryData<SetupStatus>(["setup-status"], (prev) => {
      if (!prev) return prev;
      const requiredReady =
        prev.ffmpeg.ok && prev.ffprobe.ok && (nextBrowser.ready || prev.mode === "sim");
      return {
        ...prev,
        browser: nextBrowser,
        required_ready: requiredReady,
        needs_setup: !prev.setup_completed || !requiredReady,
      };
    });
  };

  const syncAsrStatus = (nextAsr: AsrModelStatus) => {
    queryClient.setQueryData(["asr-models-status"], nextAsr);
    queryClient.setQueryData<SetupStatus>(["setup-status"], (prev) =>
      prev ? { ...prev, asr_models: nextAsr } : prev
    );
  };

  const installBrowserMutation = useMutation({
    mutationFn: () => api.setup.installBrowser(),
    onSuccess: (next) => {
      syncBrowserStatus(next);
      if (next.ready) {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
        toast.success(
          next.browser_name
            ? `已就绪，将使用 ${next.browser_name} 读取直播间`
            : "直播间读取组件已就绪"
        );
      }
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "启动安装失败，请稍后重试");
    },
  });

  const cancelBrowserInstallMutation = useMutation({
    mutationFn: () => api.setup.cancelBrowserInstall(),
    onSuccess: (next) => {
      syncBrowserStatus(next);
      toast.info("已取消安装");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "取消安装失败");
    },
  });

  const startAsrDownloadMutation = useMutation({
    mutationFn: () => api.settings.downloadAsrModels({ use_mirror: true }),
    onSuccess: (next) => {
      syncAsrStatus(next);
      if (next.download_state === "ready") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        toast.success("自动字幕组件已就绪");
      }
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "启动自动字幕下载失败");
    },
  });

  const cancelAsrDownloadMutation = useMutation({
    mutationFn: () => api.settings.cancelAsrModelsDownload(),
    onSuccess: (next) => {
      syncAsrStatus(next);
      toast.info("已取消下载，下次可继续断点续传");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "取消下载失败");
    },
  });

  const pickRecordingsDirMutation = useMutation({
    mutationFn: async (currentDir: string) => {
      const picked = await api.settings.pickDirectory({
        prompt: "选择录像保存根目录",
        default_path: currentDir || undefined,
      });
      if (picked.cancelled || !picked.path) {
        return null;
      }
      return api.settings.update({ recordings_dir: picked.path });
    },
    onSuccess: (updated) => {
      if (!updated) return;
      queryClient.setQueryData(["settings"], updated);
      setDiskWarnGb(updated.disk_warn_gb);
      void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
      void queryClient.invalidateQueries({ queryKey: ["self-check"] });
      toast.success("录像保存目录已更新");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "更改录像保存目录失败");
    },
  });

  const completeSetupMutation = useMutation({
    mutationFn: () => api.setup.complete(),
    onSuccess: (updated) => {
      queryClient.setQueryData(["setup-status"], updated);
      void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
      void queryClient.invalidateQueries({ queryKey: ["settings"] });
      onDone();
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "完成初始化失败，请先确认必需项已就绪");
    },
  });

  if (!status) {
    return (
      <div
        data-testid="setup-wizard-loading"
        className="flex h-screen w-screen flex-col items-center justify-center bg-surface-app px-6 text-ink"
      >
        <div className="flex items-center gap-2.5 text-[13.5px] text-ink-secondary">
          <Loader2 className="h-4 w-4 animate-spin" />
          <span>正在检测运行环境…</span>
        </div>
      </div>
    );
  }

  const avCoreReady = status.ffmpeg.ok && status.ffprobe.ok;
  const browser = status.browser;
  const isBrowserInstalling = browser.install_state === "installing";
  const isBrowserFailed = browser.install_state === "failed";
  const isBrowserCancelled = browser.install_state === "cancelled";

  const asr = status.asr_models;
  const isAsrDownloading = asr.download_state === "downloading";
  const isAsrWeightsReady = asr.qwen_ready && asr.vad_ready;
  const isAsrFailed = asr.download_state === "failed";
  const isAsrCancelled = asr.download_state === "cancelled";
  const isOnlyMissingVad = asr.qwen_ready && !asr.vad_ready;

  const canEnterWorkspace = status.required_ready;
  const primaryCtaLabel = !canEnterWorkspace
    ? "请先完成上面的必需项"
    : isAsrDownloading
      ? "开始使用（字幕组件将在后台继续下载）"
      : "开始使用";

  const handleEnterWorkspace = () => {
    if (!canEnterWorkspace) return;
    if (manualOpen && status.setup_completed) {
      void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
      void queryClient.invalidateQueries({ queryKey: ["settings"] });
      onDone();
      return;
    }
    completeSetupMutation.mutate();
  };

  return (
    <div
      data-testid="setup-wizard"
      className="flex min-h-screen w-screen flex-col items-center justify-center overflow-y-auto bg-surface-app px-4 py-8 text-ink"
    >
      <div className="w-full max-w-2xl rounded-2xl border border-line bg-surface-panel shadow-sm">
        {/* Header */}
        <div className="flex items-start justify-between gap-4 border-b border-line px-6 py-5">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-zinc-900 text-white shadow-sm">
              <Clapperboard className="h-5 w-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-[16px] font-semibold tracking-tight text-ink">
                  {manualOpen ? "环境检查" : "欢迎使用 LiveCut"}
                </h1>
                {status.mode === "sim" ? (
                  <span className="rounded bg-amber-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-amber-800">
                    SIM
                  </span>
                ) : null}
              </div>
              <p className="mt-0.5 text-[12.5px] text-ink-muted">
                只需确认下面几项，就可以开始录制
              </p>
            </div>
          </div>

          {manualOpen && status.setup_completed ? (
            <button
              type="button"
              data-testid="btn-close-setup-wizard"
              onClick={onDone}
              title="返回工作台"
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-line bg-surface-elevated text-ink-secondary transition-colors hover:border-line-strong hover:text-ink"
            >
              <X className="h-4 w-4" />
            </button>
          ) : null}
        </div>

        {/* Checklist Items */}
        <div className="space-y-3.5 px-6 py-5">
          {/* 1. Built-in Video Processing Component */}
          {avCoreReady ? (
            <div
              data-testid="setup-item-av-core"
              title={
                status.ffmpeg.version
                  ? `FFmpeg ${status.ffmpeg.version} / ffprobe 已内置`
                  : "FFmpeg / ffprobe 已内置"
              }
              className="flex items-center gap-2 rounded-lg border border-line/70 bg-surface-elevated/40 px-3.5 py-2 text-[12.5px] text-ink-secondary"
            >
              <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-600" />
              <span>视频处理组件已内置</span>
            </div>
          ) : (
            <div
              data-testid="setup-item-av-core"
              className="rounded-xl border border-red-200 bg-red-50/70 p-4"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="flex min-w-0 items-start gap-3">
                  <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-red-200 bg-white text-red-600">
                    <AlertTriangle className="h-4 w-4" />
                  </div>
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-[13.5px] font-semibold text-red-900">视频处理组件</h2>
                      <span className="rounded-full bg-red-600 px-2 py-0.5 text-[10.5px] font-medium text-white">
                        必需
                      </span>
                    </div>
                    <p className="mt-1 text-[12px] leading-relaxed text-red-700">
                      视频处理组件缺失，安装包可能已损坏，请重新下载安装 LiveCut
                    </p>
                  </div>
                </div>

                <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-red-100 px-2.5 py-1 text-[11.5px] font-medium text-red-700">
                  <XCircle className="h-3.5 w-3.5" />
                  <span>未就绪</span>
                </span>
              </div>
            </div>
          )}

          {/* 2. Live Stream Reader Component */}
          <div
            data-testid="setup-item-browser"
            className="rounded-xl border border-line bg-surface-elevated/50 p-4"
          >
            <div className="flex items-start justify-between gap-3">
              <div className="flex min-w-0 items-start gap-3">
                <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-line bg-white text-ink-secondary">
                  <Globe className="h-4 w-4" />
                </div>
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="text-[13.5px] font-semibold text-ink">直播间读取组件</h2>
                    <span className="rounded-full bg-zinc-900 px-2 py-0.5 text-[10.5px] font-medium text-white">
                      必需
                    </span>
                  </div>

                  <p className="mt-1 text-[12px] leading-relaxed text-ink-muted">
                    LiveCut 借助 Chrome 或 Edge 打开直播间、读取画面地址，不会改动你的浏览器和账号。已安装会自动使用，没有的话可一键安装（约{" "}
                    {browser.estimated_size_mb || 160} MB）。
                  </p>

                  {browser.ready ? (
                    <p className="mt-1.5 text-[12px] font-medium text-emerald-800">
                      ✓ 将使用 {browser.browser_name || "可用浏览器"}
                    </p>
                  ) : null}
                </div>
              </div>

              {browser.ready ? (
                <span
                  data-testid="setup-browser-ready-badge"
                  className="inline-flex shrink-0 items-center gap-1 rounded-full bg-emerald-100 px-2.5 py-1 text-[11.5px] font-medium text-emerald-800"
                >
                  <CheckCircle2 className="h-3.5 w-3.5" />
                  <span>已就绪</span>
                </span>
              ) : isBrowserInstalling ? (
                <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-sky-100 px-2.5 py-1 text-[11.5px] font-medium text-sky-800">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  <span>安装中</span>
                </span>
              ) : status.mode === "sim" ? (
                <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-amber-100 px-2.5 py-1 text-[11.5px] font-medium text-amber-800">
                  <AlertTriangle className="h-3.5 w-3.5" />
                  <span>模拟可跳过</span>
                </span>
              ) : (
                <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-red-100 px-2.5 py-1 text-[11.5px] font-medium text-red-700">
                  <XCircle className="h-3.5 w-3.5" />
                  <span>待安装</span>
                </span>
              )}
            </div>

            {/* Browser install progress or action */}
            {!browser.ready ? (
              <div className="mt-3 pl-11">
                {isBrowserInstalling ? (
                  <div
                    data-testid="setup-browser-installing"
                    className="space-y-2.5 rounded-lg border border-sky-200 bg-sky-50/70 p-3"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-[12px] font-medium text-sky-950">
                        {browser.message || "正在安装直播间读取组件…"}
                      </span>
                      <div className="flex shrink-0 items-center gap-2">
                        <span
                          data-testid="setup-browser-percent"
                          className="font-mono text-[12px] font-semibold tabular-nums text-sky-900"
                        >
                          {browser.percent.toFixed(0)}%
                        </span>
                        <button
                          type="button"
                          data-testid="btn-cancel-browser-install"
                          disabled={cancelBrowserInstallMutation.isPending}
                          onClick={() => cancelBrowserInstallMutation.mutate()}
                          className="inline-flex h-7 items-center gap-1 rounded-md border border-sky-300 bg-white px-2.5 text-[11.5px] font-medium text-sky-900 transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:opacity-50"
                        >
                          {cancelBrowserInstallMutation.isPending ? (
                            <Loader2 className="h-3 w-3 animate-spin" />
                          ) : (
                            <X className="h-3 w-3" />
                          )}
                          <span>取消</span>
                        </button>
                      </div>
                    </div>
                    <div className="h-2 w-full overflow-hidden rounded-full bg-sky-100">
                      <div
                        data-testid="setup-browser-progress-bar"
                        className="h-full rounded-full bg-sky-600 transition-[width] duration-300 ease-out"
                        style={{ width: `${Math.min(100, Math.max(0, browser.percent))}%` }}
                      />
                    </div>
                  </div>
                ) : (
                  <div className="space-y-2.5">
                    {isBrowserFailed ? (
                      <div
                        data-testid="setup-browser-error"
                        className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700"
                      >
                        <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-red-600" />
                        <span className="break-words">
                          {browser.error || browser.message || "安装失败，请重试"}
                        </span>
                      </div>
                    ) : isBrowserCancelled ? (
                      <div
                        data-testid="setup-browser-cancelled"
                        className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-800"
                      >
                        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                        <span>{browser.message || "已取消安装"}</span>
                      </div>
                    ) : null}

                    <button
                      type="button"
                      data-testid="btn-install-browser"
                      disabled={installBrowserMutation.isPending}
                      onClick={() => installBrowserMutation.mutate()}
                      className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-3.5 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:opacity-50"
                    >
                      {installBrowserMutation.isPending ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <Download className="h-3.5 w-3.5" />
                      )}
                      <span>
                        {isBrowserFailed || isBrowserCancelled
                          ? "重新安装"
                          : `一键安装（约 ${browser.estimated_size_mb || 160} MB）`}
                      </span>
                    </button>
                  </div>
                )}
              </div>
            ) : null}
          </div>

          {/* 3. Optional Auto Subtitles */}
          <div
            data-testid="setup-item-asr"
            className="rounded-xl border border-line bg-surface-elevated/50 p-4"
          >
            <div className="flex items-start justify-between gap-3">
              <div className="flex min-w-0 items-start gap-3">
                <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-line bg-white text-ink-secondary">
                  <Captions className="h-4 w-4" />
                </div>
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2
                      className="text-[13.5px] font-semibold text-ink"
                      title={asr.model_name ? `${asr.model_name} + Silero VAD` : undefined}
                    >
                      自动字幕
                    </h2>
                    <span className="rounded-full border border-line-strong bg-white px-2 py-0.5 text-[10.5px] font-medium text-ink-secondary">
                      可选
                    </span>
                  </div>
                  <p className="mt-1 text-[12px] leading-relaxed text-ink-muted">
                    在本机识别视频里的说话内容并生成字幕，不上传任何音视频。也可以以后在设置里再安装。
                  </p>
                </div>
              </div>

              {isAsrWeightsReady ? (
                <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-emerald-100 px-2.5 py-1 text-[11.5px] font-medium text-emerald-800">
                  <CheckCircle2 className="h-3.5 w-3.5" />
                  <span>已就绪</span>
                </span>
              ) : isAsrDownloading ? (
                <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-sky-100 px-2.5 py-1 text-[11.5px] font-medium text-sky-800">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  <span>下载中</span>
                </span>
              ) : (
                <span className="inline-flex shrink-0 items-center rounded-full bg-surface-muted px-2.5 py-1 text-[11.5px] font-medium text-ink-secondary">
                  可稍后安装
                </span>
              )}
            </div>

            <div className="mt-3 pl-11">
              {isAsrWeightsReady ? (
                <p
                  className="text-[12px] font-medium text-emerald-800"
                  title={asr.model_name ? `${asr.model_name} + Silero VAD` : undefined}
                >
                  ✓ 自动字幕组件已就绪
                </p>
              ) : isAsrDownloading ? (
                <div
                  data-testid="setup-asr-downloading"
                  className="space-y-2.5 rounded-lg border border-sky-200 bg-sky-50/70 p-3"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate text-[12px] font-medium text-sky-950">
                      {asr.message || "正在下载自动字幕组件…"}
                    </span>
                    <div className="flex shrink-0 items-center gap-2">
                      <span
                        data-testid="setup-asr-percent"
                        className="font-mono text-[12px] font-semibold tabular-nums text-sky-900"
                      >
                        {asr.percent.toFixed(1)}%
                      </span>
                      <button
                        type="button"
                        data-testid="btn-setup-cancel-asr"
                        disabled={cancelAsrDownloadMutation.isPending}
                        onClick={() => cancelAsrDownloadMutation.mutate()}
                        className="inline-flex h-7 items-center gap-1 rounded-md border border-sky-300 bg-white px-2.5 text-[11.5px] font-medium text-sky-900 transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:opacity-50"
                      >
                        {cancelAsrDownloadMutation.isPending ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : (
                          <X className="h-3 w-3" />
                        )}
                        <span>取消</span>
                      </button>
                    </div>
                  </div>
                  <div className="h-2 w-full overflow-hidden rounded-full bg-sky-100">
                    <div
                      className="h-full rounded-full bg-sky-600 transition-[width] duration-300 ease-out"
                      style={{ width: `${Math.min(100, Math.max(0, asr.percent))}%` }}
                    />
                  </div>
                  {asr.total_bytes > 0 || asr.downloaded_bytes > 0 ? (
                    <div className="text-right font-mono text-[11px] tabular-nums text-sky-800">
                      {formatBytes(asr.downloaded_bytes)}
                      {asr.total_bytes > 0 ? ` / ${formatBytes(asr.total_bytes)}` : ""}
                    </div>
                  ) : null}
                </div>
              ) : (
                <div className="space-y-2.5">
                  {isAsrFailed ? (
                    <div className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">
                      <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-red-600" />
                      <span className="break-words">
                        下载失败：{asr.error || asr.message || "网络异常，请重试"}
                      </span>
                    </div>
                  ) : isAsrCancelled ? (
                    <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-800">
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                      <span>已取消下载，下次可继续断点续传</span>
                    </div>
                  ) : null}

                  <button
                    type="button"
                    data-testid="btn-setup-download-asr"
                    disabled={startAsrDownloadMutation.isPending}
                    onClick={() => startAsrDownloadMutation.mutate()}
                    className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-line-strong bg-white px-3 text-[12px] font-medium text-ink transition-colors hover:bg-surface-elevated disabled:opacity-50"
                  >
                    {startAsrDownloadMutation.isPending ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Download className="h-3.5 w-3.5" />
                    )}
                    <span>
                      {isAsrFailed || isAsrCancelled
                        ? "继续下载"
                        : isOnlyMissingVad
                          ? "一键补齐字幕组件（约 2 MB）"
                          : `一键安装（约 ${asr.estimated_size_gb.toFixed(1)} GB）`}
                    </span>
                  </button>
                </div>
              )}
            </div>
          </div>

          {/* 4. Recordings Directory Confirmation */}
          <div
            data-testid="setup-item-recordings-dir"
            className="rounded-xl border border-line bg-surface-elevated/50 p-4"
          >
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex min-w-0 flex-1 items-start gap-3">
                <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-line bg-white text-ink-secondary">
                  <FolderOpen className="h-4 w-4" />
                </div>
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="text-[13.5px] font-semibold text-ink">录像保存位置</h2>
                    <span className="inline-flex items-center gap-1 rounded-full bg-surface-muted px-2 py-0.5 font-mono text-[11px] tabular-nums text-ink-secondary">
                      <HardDrive className="h-3 w-3" />
                      <span>剩余 {status.disk_free_gb.toFixed(1)} GB</span>
                    </span>
                  </div>
                  <p
                    className="mt-1 truncate text-[12px] text-ink-secondary"
                    title={status.recordings_dir}
                  >
                    <span>将保存到：</span>
                    <span className="font-mono">{status.recordings_dir}</span>
                  </p>
                </div>
              </div>

              <button
                type="button"
                data-testid="btn-setup-pick-dir"
                disabled={pickRecordingsDirMutation.isPending}
                onClick={() => pickRecordingsDirMutation.mutate(status.recordings_dir)}
                className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg border border-line-strong bg-white px-3 text-[12px] font-medium text-ink transition-colors hover:bg-surface-elevated disabled:opacity-50"
              >
                {pickRecordingsDirMutation.isPending ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <FolderSearch className="h-3.5 w-3.5" />
                )}
                <span>选择文件夹…</span>
              </button>
            </div>
          </div>
        </div>

        {/* Bottom Action Bar */}
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line bg-surface-elevated/40 px-6 py-4">
          <button
            type="button"
            data-testid="btn-setup-recheck"
            disabled={setupQuery.isFetching}
            onClick={() => void setupQuery.refetch()}
            className="inline-flex h-9 items-center gap-1.5 rounded-lg border border-line bg-white px-3.5 text-[12.5px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", setupQuery.isFetching && "animate-spin")} />
            <span>重新检测</span>
          </button>

          <button
            type="button"
            data-testid="btn-setup-enter"
            disabled={!canEnterWorkspace || completeSetupMutation.isPending}
            onClick={handleEnterWorkspace}
            className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-4 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:cursor-not-allowed disabled:bg-zinc-300 disabled:text-zinc-600"
          >
            {completeSetupMutation.isPending ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : canEnterWorkspace ? (
              <ArrowRight className="h-3.5 w-3.5" />
            ) : null}
            <span>{primaryCtaLabel}</span>
          </button>
        </div>
      </div>
    </div>
  );
}
