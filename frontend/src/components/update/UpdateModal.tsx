import { useCallback, useEffect, useRef } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  ArrowUpCircle,
  CheckCircle2,
  Download,
  ExternalLink,
  Loader2,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  X,
  XCircle,
} from "lucide-react";

import { api, ApiError } from "@/lib/api";
import { cn, formatBytes, formatShanghaiTime } from "@/lib/format";
import { toast } from "@/store/useToastStore";
import type {
  UpdateInstallRequest,
  UpdateInstallState,
  UpdateInstallStatusModel,
} from "@/types/api";

export const FALLBACK_APP_VERSION = "0.1.5";

export const ACTIVE_UPDATE_STATES = new Set<UpdateInstallState>([
  "downloading",
  "verifying",
  "installing",
  "restarting",
]);

export function formatVersionTag(version: string | null | undefined): string {
  const cleaned = (version || FALLBACK_APP_VERSION).trim().replace(/^[vV]+/, "");
  return `v${cleaned || FALLBACK_APP_VERSION}`;
}

export function buildUpdateInstallRequest(
  status: UpdateInstallStatusModel | null | undefined
): UpdateInstallRequest {
  const check = status?.latest_check;
  if (check?.update_kind === "patch" && check.patch_url) {
    return {
      download_url: check.patch_url,
      target_version: check.latest_version ?? status?.target_version ?? undefined,
      asset_name: check.patch_asset_name ?? status?.asset_name ?? undefined,
      update_kind: "patch",
      expected_sha256: check.patch_sha256 ?? undefined,
    };
  }
  return {
    download_url: check?.download_url ?? undefined,
    target_version: check?.latest_version ?? status?.target_version ?? undefined,
    asset_name: check?.asset_name ?? status?.asset_name ?? undefined,
    update_kind: check ? "dmg" : (status?.update_kind ?? undefined),
    expected_sha256: check?.dmg_sha256 ?? undefined,
  };
}

interface UpdateModalProps {
  open: boolean;
  updateStatus: UpdateInstallStatusModel | undefined;
  onClose: () => void;
}

export function UpdateModal({ open, updateStatus, onClose }: UpdateModalProps) {
  const queryClient = useQueryClient();
  const autoTriggeredForOpenRef = useRef(false);

  const state: UpdateInstallState = updateStatus?.state ?? "idle";
  const latestCheck = updateStatus?.latest_check ?? null;
  const isDownloading = state === "downloading";
  const isVerifying = state === "verifying";
  const isInstallingOrRestarting = state === "installing" || state === "restarting";
  const isReadyToRestart = state === "ready_to_restart";
  const isFailed = state === "failed";
  const isCancelled = state === "cancelled";

  const canSelfUpdate = Boolean(latestCheck?.can_self_update ?? updateStatus?.can_self_update);
  const selfUpdateReason =
    latestCheck?.self_update_reason || updateStatus?.self_update_reason || null;

  const currentVersionTag = formatVersionTag(latestCheck?.current_version);
  const targetVersionTag = formatVersionTag(
    updateStatus?.target_version ?? latestCheck?.latest_version
  );

  const packageSizeBytes =
    latestCheck?.update_kind === "patch" && latestCheck.patch_size_bytes
      ? latestCheck.patch_size_bytes
      : latestCheck?.asset_size_bytes || updateStatus?.total_bytes || 0;

  const installUpdateMutation = useMutation({
    mutationFn: (body?: UpdateInstallRequest) => api.app.installUpdate(body),
    onSuccess: (nextStatus) => {
      queryClient.setQueryData(["app-update-status"], nextStatus);
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "启动更新下载失败");
    },
  });

  const applyUpdateMutation = useMutation({
    mutationFn: () => api.app.applyUpdate(),
    onSuccess: (nextStatus) => {
      queryClient.setQueryData(["app-update-status"], nextStatus);
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "重启更新失败，请稍后重试");
    },
  });

  const cancelUpdateMutation = useMutation({
    mutationFn: () => api.app.cancelUpdate(),
    onSuccess: (nextStatus) => {
      queryClient.setQueryData(["app-update-status"], nextStatus);
      toast.info("已取消更新下载");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "取消下载失败");
    },
  });

  const openExternalMutation = useMutation({
    mutationFn: (url: string) => api.app.openExternal(url),
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "无法打开链接");
    },
  });

  const triggerDownload = useCallback(() => {
    installUpdateMutation.mutate(buildUpdateInstallRequest(updateStatus));
  }, [installUpdateMutation, updateStatus]);

  // If the user clicks "立即更新" when auto-download was off (state === "idle"),
  // start downloading immediately inside the update panel.
  useEffect(() => {
    if (!open) {
      autoTriggeredForOpenRef.current = false;
      return;
    }
    if (
      !autoTriggeredForOpenRef.current &&
      state === "idle" &&
      canSelfUpdate &&
      latestCheck?.has_update &&
      !installUpdateMutation.isPending
    ) {
      autoTriggeredForOpenRef.current = true;
      installUpdateMutation.mutate(buildUpdateInstallRequest(updateStatus));
    }
  }, [open, state, canSelfUpdate, latestCheck?.has_update, installUpdateMutation, updateStatus]);

  // Escape key closes modal unless actively installing/restarting
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !isInstallingOrRestarting) {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, isInstallingOrRestarting, onClose]);

  if (!open) return null;

  const rawPercent = updateStatus?.percent ?? 0;
  const clampedPercent = Math.min(100, Math.max(0, rawPercent));
  const displayPercent = isReadyToRestart || isInstallingOrRestarting
    ? 100
    : isVerifying
      ? clampedPercent > 0
        ? clampedPercent
        : 98
      : isDownloading
        ? clampedPercent
        : 0;

  return (
    <div
      data-testid="modal-app-update"
      role="dialog"
      aria-modal="true"
      aria-labelledby="update-modal-title"
      onClick={() => {
        if (!isInstallingOrRestarting) onClose();
      }}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 backdrop-blur-[2px]"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[85vh] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-line bg-white shadow-2xl"
      >
        {/* Header */}
        <div className="flex items-start justify-between gap-3 border-b border-line px-5 py-4">
          <div className="flex min-w-0 items-start gap-3">
            <div
              className={cn(
                "flex h-9 w-9 shrink-0 items-center justify-center rounded-xl",
                isReadyToRestart || isInstallingOrRestarting
                  ? "bg-emerald-100 text-emerald-700"
                  : "bg-zinc-900 text-white"
              )}
            >
              {isReadyToRestart || isInstallingOrRestarting ? (
                <CheckCircle2 className="h-5 w-5" />
              ) : (
                <ArrowUpCircle className="h-5 w-5" />
              )}
            </div>
            <div className="min-w-0">
              <h2 id="update-modal-title" className="text-[15px] font-semibold text-ink">
                {isReadyToRestart
                  ? `新版本 ${targetVersionTag} 已就绪`
                  : `发现新版本 ${targetVersionTag}`}
              </h2>
              <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11.5px] text-ink-muted">
                <span className="font-mono">
                  {currentVersionTag} → {targetVersionTag}
                </span>
                {latestCheck?.published_at ? (
                  <>
                    <span>·</span>
                    <span>{formatShanghaiTime(latestCheck.published_at)}</span>
                  </>
                ) : null}
                {packageSizeBytes > 0 ? (
                  <>
                    <span>·</span>
                    <span className="font-mono">{formatBytes(packageSizeBytes)}</span>
                  </>
                ) : null}
              </div>
            </div>
          </div>

          {!isInstallingOrRestarting ? (
            <button
              type="button"
              data-testid="btn-close-update-modal"
              aria-label="关闭更新面板"
              onClick={onClose}
              className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-ink-muted transition-colors hover:bg-surface-muted hover:text-ink"
            >
              <X className="h-4 w-4" />
            </button>
          ) : null}
        </div>

        {/* Body */}
        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-5 py-4">
          {/* Release Notes */}
          <div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[12px] font-semibold text-ink">更新日志</span>
              {latestCheck?.release_url ? (
                <button
                  type="button"
                  data-testid="btn-open-release-page"
                  disabled={openExternalMutation.isPending}
                  onClick={() => openExternalMutation.mutate(latestCheck.release_url!)}
                  className="inline-flex items-center gap-1 text-[11.5px] font-medium text-ink-muted transition-colors hover:text-ink"
                >
                  <span>查看详情</span>
                  <ExternalLink className="h-3 w-3" />
                </button>
              ) : null}
            </div>
            <div
              data-testid="update-release-notes"
              className="mt-1.5 max-h-52 overflow-y-auto whitespace-pre-wrap rounded-xl border border-line bg-surface-elevated/70 p-3.5 text-[12px] leading-relaxed text-ink-secondary"
            >
              {latestCheck?.release_notes?.trim() || "包含功能体验优化与稳定性修复。"}
            </div>
          </div>

          {/* Download Progress & Status */}
          {canSelfUpdate || isDownloading || isVerifying || isReadyToRestart || isInstallingOrRestarting ? (
            <div
              data-testid="card-update-modal-progress"
              className={cn(
                "space-y-2.5 rounded-xl border p-3.5",
                isReadyToRestart || isInstallingOrRestarting
                  ? "border-emerald-200 bg-emerald-50/70"
                  : isFailed
                    ? "border-red-200 bg-red-50/75"
                    : "border-line bg-surface-elevated/60"
              )}
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2">
                  {isReadyToRestart ? (
                    <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
                  ) : isInstallingOrRestarting ? (
                    <Loader2 className="h-4 w-4 shrink-0 animate-spin text-emerald-600" />
                  ) : isVerifying ? (
                    <ShieldCheck className="h-4 w-4 shrink-0 text-sky-600" />
                  ) : isDownloading || installUpdateMutation.isPending ? (
                    <Loader2 className="h-4 w-4 shrink-0 animate-spin text-sky-600" />
                  ) : isFailed ? (
                    <XCircle className="h-4 w-4 shrink-0 text-red-600" />
                  ) : (
                    <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600" />
                  )}
                  <span
                    className={cn(
                      "truncate text-[12.5px] font-medium",
                      isReadyToRestart || isInstallingOrRestarting
                        ? "text-emerald-950"
                        : isFailed
                          ? "text-red-800"
                          : "text-ink"
                    )}
                  >
                    {isReadyToRestart
                      ? "更新已下载完成"
                      : isInstallingOrRestarting
                        ? "正在安装新版本并重启 LiveCut，请稍候…"
                        : isVerifying
                          ? updateStatus?.message || "正在校验更新包…"
                          : isDownloading || installUpdateMutation.isPending
                            ? updateStatus?.message || "正在下载更新…"
                            : isFailed
                              ? updateStatus?.error || updateStatus?.message || "更新下载失败"
                              : isCancelled
                                ? "已取消下载"
                                : "准备下载更新…"}
                  </span>
                </div>

                <div className="flex shrink-0 items-center gap-2">
                  {!isFailed && !isCancelled ? (
                    <span
                      data-testid="self-update-percent"
                      className={cn(
                        "font-mono text-[12px] font-semibold tabular-nums",
                        isReadyToRestart || isInstallingOrRestarting
                          ? "text-emerald-800"
                          : "text-ink-secondary"
                      )}
                    >
                      {isReadyToRestart || isInstallingOrRestarting
                        ? "100%"
                        : `${displayPercent.toFixed(1)}%`}
                    </span>
                  ) : null}

                  {isDownloading ? (
                    <button
                      type="button"
                      data-testid="btn-cancel-self-update"
                      disabled={cancelUpdateMutation.isPending}
                      onClick={() => cancelUpdateMutation.mutate()}
                      className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-white px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:opacity-50"
                    >
                      {cancelUpdateMutation.isPending ? (
                        <Loader2 className="h-3 w-3 animate-spin" />
                      ) : (
                        <X className="h-3 w-3" />
                      )}
                      <span>取消</span>
                    </button>
                  ) : null}
                </div>
              </div>

              {/* Progress bar */}
              <div className="h-1.5 w-full overflow-hidden rounded-full bg-zinc-200/80">
                <div
                  data-testid="self-update-progress-bar"
                  className={cn(
                    "h-full rounded-full transition-[width] duration-300 ease-out",
                    isReadyToRestart || isInstallingOrRestarting
                      ? "bg-emerald-500"
                      : isFailed
                        ? "bg-red-400"
                        : "bg-sky-500",
                    isVerifying && "animate-pulse"
                  )}
                  style={{ width: `${displayPercent}%` }}
                />
              </div>

              {/* Bottom caption inside progress box */}
              <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px]">
                {isReadyToRestart ? (
                  <span className="font-medium text-emerald-900">
                    需要重启软件后生效，录制期间建议先选「暂不重启」
                  </span>
                ) : isInstallingOrRestarting ? (
                  <span className="text-emerald-900/80">软件重启完成后页面会自动刷新</span>
                ) : isDownloading && updateStatus ? (
                  <>
                    <span className="text-ink-muted">下载完成后可选择是否重启</span>
                    <span className="font-mono tabular-nums text-ink-secondary">
                      {formatBytes(updateStatus.downloaded_bytes)}
                      {updateStatus.total_bytes > 0
                        ? ` / ${formatBytes(updateStatus.total_bytes)}`
                        : ""}
                      {updateStatus.speed_bps > 0
                        ? ` · ${formatBytes(updateStatus.speed_bps)}/s`
                        : ""}
                    </span>
                  </>
                ) : isVerifying ? (
                  <span className="text-ink-muted">校验通过后即可点击「立即重启」生效</span>
                ) : isFailed || isCancelled ? (
                  <span className={isFailed ? "text-red-700" : "text-ink-muted"}>
                    {isFailed ? "请检查网络连接后重试" : "点击下方按钮可重新下载更新"}
                  </span>
                ) : (
                  <span className="text-ink-muted">正在连接更新服务器…</span>
                )}
              </div>
            </div>
          ) : (
            <div
              data-testid="card-update-manual-only"
              className="space-y-1 rounded-xl border border-line bg-surface-elevated/60 p-3.5 text-[12px] text-ink-secondary"
            >
              <p>{selfUpdateReason || "当前环境暂不支持自动安装，可手动下载最新版安装包。"}</p>
            </div>
          )}
        </div>

        {/* Footer Actions */}
        <div className="flex items-center justify-end gap-2 border-t border-line bg-surface-elevated/40 px-5 py-3.5">
          {isInstallingOrRestarting ? (
            <div className="inline-flex items-center gap-2 text-[12px] font-medium text-emerald-800">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              <span>正在重启应用…</span>
            </div>
          ) : isReadyToRestart ? (
            <>
              <button
                type="button"
                data-testid="btn-defer-update-restart"
                disabled={applyUpdateMutation.isPending}
                onClick={onClose}
                className="inline-flex h-9 items-center rounded-lg border border-line bg-white px-4 text-[12.5px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
              >
                暂不重启
              </button>
              <button
                type="button"
                data-testid="btn-apply-update-restart"
                disabled={applyUpdateMutation.isPending}
                onClick={() => applyUpdateMutation.mutate()}
                className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-4 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:opacity-50"
              >
                {applyUpdateMutation.isPending ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <RotateCcw className="h-3.5 w-3.5" />
                )}
                <span>立即重启</span>
              </button>
            </>
          ) : isDownloading || isVerifying || installUpdateMutation.isPending ? (
            <>
              <button
                type="button"
                data-testid="btn-defer-update-restart"
                onClick={onClose}
                className="inline-flex h-9 items-center rounded-lg border border-line bg-white px-4 text-[12.5px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink"
              >
                暂不重启
              </button>
              <button
                type="button"
                data-testid="btn-apply-update-restart"
                disabled
                className="inline-flex h-9 cursor-not-allowed items-center gap-1.5 rounded-lg bg-zinc-900/40 px-4 text-[12.5px] font-medium text-white"
              >
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                <span>立即重启</span>
              </button>
            </>
          ) : canSelfUpdate ? (
            <>
              <button
                type="button"
                data-testid="btn-defer-update-restart"
                onClick={onClose}
                className="inline-flex h-9 items-center rounded-lg border border-line bg-white px-4 text-[12.5px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink"
              >
                暂不重启
              </button>
              <button
                type="button"
                data-testid="btn-retry-self-update"
                onClick={triggerDownload}
                className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-4 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800"
              >
                <RefreshCw className="h-3.5 w-3.5" />
                <span>{isFailed ? "重试下载" : "开始下载"}</span>
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                onClick={onClose}
                className="inline-flex h-9 items-center rounded-lg border border-line bg-white px-4 text-[12.5px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink"
              >
                暂不更新
              </button>
              {latestCheck?.download_url ? (
                <button
                  type="button"
                  data-testid="btn-download-dmg"
                  disabled={openExternalMutation.isPending}
                  onClick={() => openExternalMutation.mutate(latestCheck.download_url!)}
                  className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-4 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:opacity-50"
                >
                  <Download className="h-3.5 w-3.5" />
                  <span>下载新版 .dmg</span>
                </button>
              ) : null}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
