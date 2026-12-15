import { useEffect, useRef, useState, type ChangeEvent, type FormEvent, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  ArrowUpCircle,
  Bookmark,
  Captions,
  Check,
  CheckCircle2,
  ChevronDown,
  Cpu,
  Download,
  ExternalLink,
  FolderCog,
  FolderOpen,
  FolderSearch,
  HardDrive,
  Loader2,
  Pencil,
  RefreshCw,
  RotateCcw,
  Save,
  Settings as SettingsIcon,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Trash2,
  Upload,
  Wand2,
  X,
  XCircle,
} from "lucide-react";

import { api, ApiError } from "@/lib/api";
import { cn, formatBytes, formatShanghaiTime } from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";
import type {
  BrowserInstallStatus,
  SavedRoom,
  SettingsUpdateRequest,
  SetupStatus,
  SliceMode,
  ToolCheck,
  UpdateCheckResponse,
  UpdateInstallRequest,
  UpdateInstallState,
} from "@/types/api";

const RETENTION_PRESETS = [
  { days: 0, label: "仅手动清理" },
  { days: 7, label: "7 天" },
  { days: 14, label: "14 天" },
  { days: 30, label: "30 天" },
] as const;

const FIXED_ASR_MODEL_NAME = "Qwen3-ASR-1.7B-6bit";
const MAX_ASR_HOTWORDS = 150;
const FALLBACK_APP_VERSION = "0.1.4";
const ACTIVE_UPDATE_STATES = new Set<UpdateInstallState>([
  "downloading",
  "verifying",
  "installing",
  "restarting",
]);

function formatVersionTag(version: string | null | undefined): string {
  const cleaned = (version || FALLBACK_APP_VERSION).trim().replace(/^[vV]+/, "");
  return `v${cleaned || FALLBACK_APP_VERSION}`;
}

function parseHotwordsInput(raw: string): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  const normalized = raw.replace(/^\uFEFF/, "");
  for (const part of normalized.split(/[,，、;；\n\r]+/)) {
    const cleaned = part.trim();
    if (!cleaned || seen.has(cleaned)) continue;
    seen.add(cleaned);
    result.push(cleaned);
  }
  return result;
}

interface SettingsFormState {
  recordings_dir: string;
  slice_mode: SliceMode;
  min_clip_sec: string;
  auto_export_tail: boolean;
  prebuffer_gop_sec: string;
  disk_warn_gb: string;
  disk_stop_gb: string;
  raw_retention_days: string;
  asr_models_dir: string;
  asr_model_name: string;
  asr_hotwords_text: string;
  asr_auto_transcribe: boolean;
  auto_download_updates: boolean;
}

interface SettingsPageProps {
  onOpenSetupWizard?: () => void;
}

function ToolCheckCard({
  title,
  subtitle,
  check,
  optionalNote,
  optionalBadgeLabel = "模拟可跳过",
  footer,
}: {
  title: string;
  subtitle: string;
  check: ToolCheck;
  optionalNote?: string;
  optionalBadgeLabel?: string;
  footer?: ReactNode;
}) {
  return (
    <div className="flex flex-col justify-between gap-2.5 rounded-xl border border-line bg-surface-elevated/60 p-3.5">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-[13px] font-semibold text-ink">{title}</span>
            <span className="text-[11px] text-ink-muted">{subtitle}</span>
          </div>
          <p className="mt-1 text-[12px] text-ink-secondary">{check.message || "—"}</p>
          {check.version ? (
            <p className="mt-1 font-mono text-[11px] text-ink-muted">版本：{check.version}</p>
          ) : null}
          {check.path ? (
            <p className="mt-0.5 truncate font-mono text-[11px] text-ink-muted" title={check.path}>
              路径：{check.path}
            </p>
          ) : null}
          {optionalNote ? (
            <p className="mt-1 text-[11px] text-amber-700">{optionalNote}</p>
          ) : null}
        </div>

        <span
          className={cn(
            "inline-flex shrink-0 items-center gap-1 rounded-full px-2.5 py-1 text-[11.5px] font-medium",
            check.ok
              ? "bg-emerald-100 text-emerald-800"
              : optionalNote
                ? "bg-amber-100 text-amber-800"
                : "bg-red-100 text-red-700"
          )}
        >
          {check.ok ? (
            <>
              <CheckCircle2 className="h-3.5 w-3.5" />
              <span>通过</span>
            </>
          ) : optionalNote ? (
            <>
              <AlertTriangle className="h-3.5 w-3.5" />
              <span>{optionalBadgeLabel}</span>
            </>
          ) : (
            <>
              <XCircle className="h-3.5 w-3.5" />
              <span>异常</span>
            </>
          )}
        </span>
      </div>
      {footer ? <div className="border-t border-line/70 pt-2.5">{footer}</div> : null}
    </div>
  );
}

export function SettingsPage({ onOpenSetupWizard }: SettingsPageProps = {}) {
  const queryClient = useQueryClient();
  const setDiskWarnGb = useRecorderStore((s) => s.setDiskWarnGb);

  const settingsQuery = useQuery({
    queryKey: ["settings"],
    queryFn: () => api.settings.get(),
  });

  const roomsQuery = useQuery({
    queryKey: ["rooms"],
    queryFn: () => api.rooms.list(),
  });

  const selfCheckQuery = useQuery({
    queryKey: ["self-check"],
    queryFn: () => api.settings.selfCheck(),
  });

  const asrModelStatusQuery = useQuery({
    queryKey: ["asr-models-status"],
    queryFn: () => api.settings.asrModelsStatus(),
    refetchInterval: (query) =>
      query.state.data?.download_state === "downloading" ? 1000 : false,
  });

  const setupStatusQuery = useQuery({
    queryKey: ["setup-status"],
    queryFn: () => api.setup.status(),
    refetchInterval: (query) =>
      query.state.data?.browser.install_state === "installing" ? 1000 : false,
  });

  const updateStatusQuery = useQuery({
    queryKey: ["app-update-status"],
    queryFn: () => api.app.updateStatus(),
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      return state && ACTIVE_UPDATE_STATES.has(state) ? 800 : false;
    },
  });

  const [form, setForm] = useState<SettingsFormState | null>(null);
  const [saveMessage, setSaveMessage] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const [useMirror, setUseMirror] = useState(true);
  const [updateResult, setUpdateResult] = useState<UpdateCheckResponse | null>(null);
  const [deferUpdateRestart, setDeferUpdateRestart] = useState(false);
  const [envDetailsExpanded, setEnvDetailsExpanded] = useState(false);
  const hotwordsFileInputRef = useRef<HTMLInputElement | null>(null);

  const [editingRoomId, setEditingRoomId] = useState<string | null>(null);
  const [editingName, setEditingName] = useState("");
  const [confirmDeleteRoomId, setConfirmDeleteRoomId] = useState<string | null>(null);
  const [roomFeedback, setRoomFeedback] = useState<string | null>(null);

  useEffect(() => {
    if (!settingsQuery.data) return;
    const d = settingsQuery.data;
    setForm({
      recordings_dir: d.recordings_dir,
      slice_mode: d.slice_mode,
      min_clip_sec: String(d.min_clip_sec),
      auto_export_tail: d.auto_export_tail,
      prebuffer_gop_sec: String(d.prebuffer_gop_sec),
      disk_warn_gb: String(d.disk_warn_gb),
      disk_stop_gb: String(d.disk_stop_gb),
      raw_retention_days: String(d.raw_retention_days ?? 0),
      asr_models_dir: d.asr_models_dir || d.default_asr_models_dir || "",
      asr_model_name: d.asr_model_name || "Qwen3-ASR-1.7B-6bit",
      asr_hotwords_text: (d.asr_hotwords ?? []).join("\n"),
      asr_auto_transcribe: Boolean(d.asr_auto_transcribe),
      auto_download_updates: d.auto_download_updates ?? true,
    });
  }, [settingsQuery.data]);

  const pickDirectoryMutation = useMutation({
    mutationFn: () => api.settings.pickDirectory(),
    onSuccess: (res) => {
      if (res.cancelled || !res.path) {
        return;
      }
      setForm((prev) => (prev ? { ...prev, recordings_dir: res.path! } : prev));
      setSaveMessage(null);
      toast.info("已选择新目录，点击下方保存生效（历史场次仍保留原目录不受影响）");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "打开系统目录选择器失败");
    },
  });

  const pickAsrModelsDirMutation = useMutation({
    mutationFn: (defaultPath: string) =>
      api.settings.pickDirectory({
        prompt: "选择本地语音识别模型目录",
        default_path: defaultPath || undefined,
      }),
    onSuccess: (res) => {
      if (res.cancelled || !res.path) {
        return;
      }
      setForm((prev) => (prev ? { ...prev, asr_models_dir: res.path! } : prev));
      setSaveMessage(null);
      toast.info("已选择本地语音模型目录，点击下方保存生效");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "打开系统目录选择器失败");
    },
  });

  const openRecordingsDirMutation = useMutation({
    mutationFn: () => api.settings.openRecordingsDir(),
    onSuccess: () => {
      toast.success("已在 Finder 中打开录像根目录");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "打开录像根目录失败");
    },
  });

  const updateSettingsMutation = useMutation({
    mutationFn: (payload: SettingsUpdateRequest) => api.settings.update(payload),
    onSuccess: (updated) => {
      queryClient.setQueryData(["settings"], updated);
      setDiskWarnGb(updated.disk_warn_gb);
      void selfCheckQuery.refetch();
      void queryClient.invalidateQueries({ queryKey: ["asr-models-status"] });
      void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
      setSaveMessage({ kind: "ok", text: "设置已保存并立即生效" });
    },
    onError: (err) => {
      setSaveMessage({
        kind: "err",
        text: err instanceof ApiError ? err.detail : "保存设置失败",
      });
    },
  });

  const syncBrowserInstallCache = (nextBrowser: BrowserInstallStatus) => {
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

  const installBrowserMutation = useMutation({
    mutationFn: () => api.setup.installBrowser(),
    onSuccess: (next) => {
      syncBrowserInstallCache(next);
      if (next.ready) {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
        toast.success(next.browser_name ? `${next.browser_name} 已就绪` : "内置 Chromium 安装完成");
      }
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "启动内置 Chromium 安装失败");
    },
  });

  const cancelBrowserInstallMutation = useMutation({
    mutationFn: () => api.setup.cancelBrowserInstall(),
    onSuccess: (next) => {
      syncBrowserInstallCache(next);
      toast.info("已取消内置 Chromium 安装");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "取消内置 Chromium 安装失败");
    },
  });

  const toggleAutoDownloadMutation = useMutation({
    mutationFn: (next: boolean) => api.settings.update({ auto_download_updates: next }),
    onSuccess: (updated, next) => {
      const enabled = updated.auto_download_updates ?? next;
      queryClient.setQueryData(["settings"], updated);
      setForm((prev) => (prev ? { ...prev, auto_download_updates: enabled } : prev));
      toast.success(enabled ? "已开启后台自动下载更新" : "已关闭后台自动下载更新");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "更新自动下载设置失败");
    },
  });

  const checkUpdateMutation = useMutation({
    mutationFn: (repo?: string) => api.app.checkUpdate(repo),
    onSuccess: (res) => {
      setUpdateResult(res);
      void queryClient.invalidateQueries({ queryKey: ["app-update-status"] });
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "检查更新失败");
    },
  });

  const installUpdateMutation = useMutation({
    mutationFn: (body?: UpdateInstallRequest) => api.app.installUpdate(body),
    onSuccess: (status) => {
      setDeferUpdateRestart(false);
      queryClient.setQueryData(["app-update-status"], status);
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "启动在线更新下载失败");
    },
  });

  const applyUpdateMutation = useMutation({
    mutationFn: () => api.app.applyUpdate(),
    onSuccess: (status) => {
      setDeferUpdateRestart(false);
      queryClient.setQueryData(["app-update-status"], status);
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "应用更新并重启失败");
    },
  });

  const cancelUpdateMutation = useMutation({
    mutationFn: () => api.app.cancelUpdate(),
    onSuccess: (status) => {
      setDeferUpdateRestart(false);
      queryClient.setQueryData(["app-update-status"], status);
      toast.info("已取消更新下载");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "取消更新下载失败");
    },
  });

  const isUpdateRestarting = updateStatusQuery.data?.state === "restarting";
  const isUpdateReadyToRestart = updateStatusQuery.data?.state === "ready_to_restart";

  useEffect(() => {
    if (!isUpdateReadyToRestart) {
      setDeferUpdateRestart(false);
    }
  }, [isUpdateReadyToRestart]);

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

  const openExternalMutation = useMutation({
    mutationFn: (url: string) => api.app.openExternal(url),
    onSuccess: () => {
      toast.success("已在默认浏览器中打开链接");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "打开外部链接失败");
    },
  });

  const startAsrDownloadMutation = useMutation({
    mutationFn: () => api.settings.downloadAsrModels({ use_mirror: useMirror }),
    onSuccess: (status) => {
      queryClient.setQueryData(["asr-models-status"], status);
      if (status.download_state === "ready") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        toast.success("本地语音识别模型已就绪");
      }
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "启动模型下载失败");
    },
  });

  const cancelAsrDownloadMutation = useMutation({
    mutationFn: () => api.settings.cancelAsrModelsDownload(),
    onSuccess: (status) => {
      queryClient.setQueryData(["asr-models-status"], status);
      toast.info("已取消模型下载，已下载分片已保留以便断点续传");
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : "取消模型下载失败");
    },
  });

  const renameRoomMutation = useMutation({
    mutationFn: ({ roomId, name }: { roomId: string; name: string }) =>
      api.rooms.rename(roomId, { name }),
    onSuccess: () => {
      setEditingRoomId(null);
      setEditingName("");
      setRoomFeedback(null);
      void queryClient.invalidateQueries({ queryKey: ["rooms"] });
    },
    onError: (err) => {
      setRoomFeedback(err instanceof ApiError ? err.detail : "重命名失败");
    },
  });

  const deleteRoomMutation = useMutation({
    mutationFn: (roomId: string) => api.rooms.remove(roomId),
    onSuccess: () => {
      setConfirmDeleteRoomId(null);
      setRoomFeedback(null);
      void queryClient.invalidateQueries({ queryKey: ["rooms"] });
    },
    onError: (err) => {
      setRoomFeedback(err instanceof ApiError ? err.detail : "删除常用直播间失败");
    },
  });

  const handleSaveSettings = (e: FormEvent) => {
    e.preventDefault();
    if (!form) return;
    setSaveMessage(null);

    const minClip = Number(form.min_clip_sec);
    const prebuffer = Number(form.prebuffer_gop_sec);
    const warnGb = Number(form.disk_warn_gb);
    const stopGb = Number(form.disk_stop_gb);
    const retentionDays = Number(form.raw_retention_days);

    if (!form.recordings_dir.trim()) {
      setSaveMessage({ kind: "err", text: "录像保存目录不能为空" });
      return;
    }
    if (!Number.isFinite(minClip) || minClip < 0.5 || minClip > 10) {
      setSaveMessage({ kind: "err", text: "最短切片时长需在 0.5 ~ 10.0 秒之间" });
      return;
    }
    if (!Number.isFinite(prebuffer) || prebuffer < 1 || prebuffer > 10) {
      setSaveMessage({ kind: "err", text: "开录 GOP 预缓冲需在 1.0 ~ 10.0 秒之间" });
      return;
    }
    if (!Number.isFinite(warnGb) || warnGb < 0.5 || !Number.isFinite(stopGb) || stopGb < 0.2) {
      setSaveMessage({ kind: "err", text: "请填写合法的磁盘空间阈值" });
      return;
    }
    if (stopGb >= warnGb) {
      setSaveMessage({ kind: "err", text: "磁盘硬停阈值必须小于告警阈值" });
      return;
    }
    if (!Number.isInteger(retentionDays) || retentionDays < 0 || retentionDays > 3650) {
      setSaveMessage({ kind: "err", text: "母带自动清理天数需为 0 ~ 3650 之间的整数" });
      return;
    }

    const parsedHotwords = parseHotwordsInput(form.asr_hotwords_text);
    if (parsedHotwords.length > MAX_ASR_HOTWORDS) {
      setSaveMessage({
        kind: "err",
        text: `专有名词热词最多支持 ${MAX_ASR_HOTWORDS} 条（当前 ${parsedHotwords.length} 条）`,
      });
      return;
    }

    updateSettingsMutation.mutate({
      recordings_dir: form.recordings_dir.trim(),
      slice_mode: form.slice_mode,
      min_clip_sec: minClip,
      auto_export_tail: form.auto_export_tail,
      prebuffer_gop_sec: prebuffer,
      disk_warn_gb: warnGb,
      disk_stop_gb: stopGb,
      raw_retention_days: retentionDays,
      asr_models_dir: form.asr_models_dir.trim(),
      asr_model_name: FIXED_ASR_MODEL_NAME,
      asr_hotwords: parsedHotwords,
      asr_auto_transcribe: form.asr_auto_transcribe,
      auto_download_updates: form.auto_download_updates,
    });
  };

  const handleImportHotwordsFile = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file || !form) return;

    try {
      const content = await file.text();
      const importedWords = parseHotwordsInput(content);
      if (importedWords.length === 0) {
        toast.info("所选文件中未解析到有效词条");
        return;
      }

      const existingWords = parseHotwordsInput(form.asr_hotwords_text);
      const merged: string[] = [];
      const seen = new Set<string>();
      for (const word of [...existingWords, ...importedWords]) {
        if (seen.has(word)) continue;
        seen.add(word);
        merged.push(word);
      }

      const truncated = merged.length > MAX_ASR_HOTWORDS;
      const finalWords = truncated ? merged.slice(0, MAX_ASR_HOTWORDS) : merged;
      const addedCount = Math.max(0, finalWords.length - existingWords.length);

      setForm({
        ...form,
        asr_hotwords_text: finalWords.join("\n"),
      });
      setSaveMessage(null);

      if (addedCount === 0 && !truncated) {
        toast.info("文件中的词条已全部存在，无需重复导入");
      } else if (truncated) {
        toast.warning(
          `已导入 ${addedCount} 个词条（超出 ${MAX_ASR_HOTWORDS} 条上限已截断保留前 ${MAX_ASR_HOTWORDS} 条），点击下方保存生效`
        );
      } else {
        toast.success(`已导入 ${addedCount} 个词条，点击下方保存生效`);
      }
    } catch {
      toast.error("读取词表文件失败，请确认文件为 UTF-8 编码文本");
    }
  };

  const handleExportHotwords = () => {
    if (!form) return;
    const words = parseHotwordsInput(form.asr_hotwords_text);
    if (words.length === 0) return;

    const blob = new Blob([`${words.join("\n")}\n`], {
      type: "text/plain;charset=utf-8",
    });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "hotwords.txt";
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    toast.success(`已导出 ${words.length} 个词条至 hotwords.txt`);
  };

  const handleClearHotwords = () => {
    if (!form) return;
    setForm({ ...form, asr_hotwords_text: "" });
    setSaveMessage(null);
    toast.info("已清空热词表，点击下方保存生效");
  };

  const startRenameRoom = (room: SavedRoom) => {
    setConfirmDeleteRoomId(null);
    setEditingRoomId(room.room_id);
    setEditingName(room.name || room.room_id);
    setRoomFeedback(null);
  };

  const selfCheck = selfCheckQuery.data;
  const asrModelStatus = asrModelStatusQuery.data;
  const browserInstallStatus = setupStatusQuery.data?.browser;
  const updateInstallStatus = updateStatusQuery.data;
  const effectiveUpdateResult: UpdateCheckResponse | null =
    updateResult ?? updateInstallStatus?.latest_check ?? null;
  const isUpToDate = Boolean(
    effectiveUpdateResult &&
      !effectiveUpdateResult.has_update &&
      !effectiveUpdateResult.error &&
      effectiveUpdateResult.configured &&
      effectiveUpdateResult.latest_version
  );
  const autoDownloadUpdates =
    form?.auto_download_updates ?? settingsQuery.data?.auto_download_updates ?? true;
  const updateInstallState = updateInstallStatus?.state ?? "idle";
  const isSelfUpdateActive = ACTIVE_UPDATE_STATES.has(updateInstallState);
  const isSelfUpdateReadyToRestart = updateInstallState === "ready_to_restart";
  const isSelfUpdateFailed = updateInstallState === "failed";
  const isSelfUpdateCancelled = updateInstallState === "cancelled";
  const showNonLatestStatusCard = Boolean(
    effectiveUpdateResult && !effectiveUpdateResult.has_update && !isUpToDate
  );
  const hasUpdatePanelContent = Boolean(
    effectiveUpdateResult?.has_update ||
      showNonLatestStatusCard ||
      isSelfUpdateActive ||
      isSelfUpdateReadyToRestart ||
      isSelfUpdateFailed ||
      isSelfUpdateCancelled
  );
  const selfUpdateDisabledReason =
    effectiveUpdateResult?.self_update_reason || updateInstallStatus?.self_update_reason || null;
  const canRetrySelfUpdate = Boolean(
    effectiveUpdateResult?.can_self_update ?? updateInstallStatus?.can_self_update
  );

  const handleStartSelfUpdate = () => {
    if (effectiveUpdateResult?.update_kind === "patch" && effectiveUpdateResult.patch_url) {
      installUpdateMutation.mutate({
        download_url: effectiveUpdateResult.patch_url,
        target_version:
          effectiveUpdateResult.latest_version ??
          updateInstallStatus?.target_version ??
          undefined,
        asset_name:
          effectiveUpdateResult.patch_asset_name ??
          updateInstallStatus?.asset_name ??
          undefined,
        update_kind: "patch",
        expected_sha256: effectiveUpdateResult.patch_sha256 ?? undefined,
      });
      return;
    }

    installUpdateMutation.mutate({
      download_url: effectiveUpdateResult?.download_url ?? undefined,
      target_version:
        effectiveUpdateResult?.latest_version ?? updateInstallStatus?.target_version ?? undefined,
      asset_name:
        effectiveUpdateResult?.asset_name ?? updateInstallStatus?.asset_name ?? undefined,
      update_kind: effectiveUpdateResult
        ? "dmg"
        : (updateInstallStatus?.update_kind ?? undefined),
      expected_sha256: effectiveUpdateResult?.dmg_sha256 ?? undefined,
    });
  };

  const renderSelfUpdateReadyToRestart = () => {
    if (!updateInstallStatus || !isSelfUpdateReadyToRestart) return null;
    const readyVersionTag = formatVersionTag(
      updateInstallStatus.target_version || effectiveUpdateResult?.latest_version
    );

    if (deferUpdateRestart) {
      return (
        <div
          data-testid="card-self-update-deferred"
          className="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-emerald-200 bg-emerald-50/75 px-3.5 py-2.5 text-[12px] text-emerald-900"
        >
          <div className="flex min-w-0 items-center gap-2">
            <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
            <span className="min-w-0">
              已暂缓重启（{readyVersionTag} 已就绪），随时可点击「立即重启生效」
            </span>
          </div>
          <button
            type="button"
            data-testid="btn-apply-update-restart"
            disabled={applyUpdateMutation.isPending}
            onClick={() => applyUpdateMutation.mutate()}
            className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg bg-emerald-700 px-2.5 text-[11.5px] font-medium text-white shadow-sm transition-colors hover:bg-emerald-800 disabled:opacity-50"
          >
            {applyUpdateMutation.isPending ? (
              <Loader2 className="h-3 w-3 animate-spin" />
            ) : (
              <RotateCcw className="h-3 w-3" />
            )}
            <span>立即重启生效</span>
          </button>
        </div>
      );
    }

    return (
      <div
        data-testid="card-self-update-ready"
        className="space-y-3 rounded-xl border border-emerald-200 bg-emerald-50/90 p-3.5"
      >
        <div className="flex items-center gap-2">
          <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
          <p className="text-[12.5px] font-semibold text-emerald-950">
            新版本 {readyVersionTag} 已就绪
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            data-testid="btn-apply-update-restart"
            disabled={applyUpdateMutation.isPending}
            onClick={() => applyUpdateMutation.mutate()}
            className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-emerald-700 px-3 text-[12px] font-medium text-white shadow-sm transition-colors hover:bg-emerald-800 disabled:opacity-50"
          >
            {applyUpdateMutation.isPending ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <RotateCcw className="h-3.5 w-3.5" />
            )}
            <span>立即重启生效</span>
          </button>
          <button
            type="button"
            data-testid="btn-defer-update-restart"
            disabled={applyUpdateMutation.isPending}
            onClick={() => {
              setDeferUpdateRestart(true);
              toast.info("已暂缓重启，随时可点击「立即重启生效」");
            }}
            className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-emerald-300 bg-white px-3 text-[12px] font-medium text-emerald-900 transition-colors hover:bg-emerald-50 disabled:opacity-50"
          >
            <span>先不重启（稍后再说）</span>
          </button>
        </div>
      </div>
    );
  };

  const renderSelfUpdateProgress = () => {
    if (!updateInstallStatus || !isSelfUpdateActive) return null;

    if (
      updateInstallStatus.state === "restarting" ||
      updateInstallStatus.state === "installing"
    ) {
      return (
        <div
          data-testid="card-self-update-progress"
          className="rounded-xl border border-emerald-200 bg-emerald-50/90 p-3.5"
        >
          <div className="flex items-center gap-2.5">
            <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
            <div className="min-w-0 flex-1">
              <p className="text-[12.5px] font-semibold text-emerald-950">
                正在替换为新版本并重启 LiveCut，请稍候...
              </p>
              {updateInstallStatus.message &&
              !updateInstallStatus.message.includes("正在替换为新版本并重启") ? (
                <p className="mt-0.5 text-[11.5px] text-emerald-800/90">
                  {updateInstallStatus.message}
                </p>
              ) : null}
            </div>
            <Loader2 className="h-4 w-4 shrink-0 animate-spin text-emerald-600" />
          </div>
        </div>
      );
    }

    const isDownloading = updateInstallStatus.state === "downloading";
    const isVerifying = updateInstallStatus.state === "verifying";
    const defaultStageMsg = isDownloading
      ? `正在下载 ${updateInstallStatus.asset_name || "更新包"}...`
      : "正在校验安装包签名与完整性...";
    const clampedPercent = Math.min(100, Math.max(0, updateInstallStatus.percent));
    const barPercent = isDownloading
      ? clampedPercent
      : clampedPercent > 0
        ? clampedPercent
        : 95;

    return (
      <div
        data-testid="card-self-update-progress"
        className="space-y-2.5 rounded-xl border border-sky-200 bg-sky-50/75 p-3.5"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            {isVerifying ? (
              <ShieldCheck className="h-4 w-4 shrink-0 text-sky-600" />
            ) : (
              <Loader2 className="h-4 w-4 shrink-0 animate-spin text-sky-600" />
            )}
            <span className="truncate text-[12.5px] font-semibold text-sky-950">
              {updateInstallStatus.message || defaultStageMsg}
            </span>
          </div>

          <div className="flex shrink-0 items-center gap-2.5">
            {isDownloading || clampedPercent > 0 ? (
              <span
                data-testid="self-update-percent"
                className="font-mono text-[12px] font-semibold tabular-nums text-sky-900"
              >
                {clampedPercent.toFixed(1)}%
              </span>
            ) : null}
            {isDownloading ? (
              <button
                type="button"
                data-testid="btn-cancel-self-update"
                disabled={cancelUpdateMutation.isPending}
                onClick={() => cancelUpdateMutation.mutate()}
                className="inline-flex h-7 items-center gap-1 rounded-md border border-sky-300 bg-white px-2.5 text-[11.5px] font-medium text-sky-900 transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:opacity-50"
              >
                {cancelUpdateMutation.isPending ? (
                  <Loader2 className="h-3 w-3 animate-spin" />
                ) : (
                  <X className="h-3 w-3" />
                )}
                <span>取消下载</span>
              </button>
            ) : null}
          </div>
        </div>

        <div className="h-2 w-full overflow-hidden rounded-full bg-sky-100">
          <div
            data-testid="self-update-progress-bar"
            className={cn(
              "h-full rounded-full bg-sky-600 transition-[width] duration-300 ease-out",
              !isDownloading ? "animate-pulse" : ""
            )}
            style={{ width: `${barPercent}%` }}
          />
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px] text-sky-900/90">
          <div className="flex min-w-0 items-center gap-2">
            <span className="truncate font-mono">
              {updateInstallStatus.asset_name ||
                (updateInstallStatus.target_version
                  ? `LiveCut ${formatVersionTag(updateInstallStatus.target_version)}`
                  : "LiveCut 更新包")}
            </span>
            {updateInstallStatus.source_label ? (
              <span
                data-testid="self-update-source-label"
                className="shrink-0 rounded bg-sky-100/90 px-1.5 py-0.5 text-[10.5px] font-medium text-sky-800"
              >
                {updateInstallStatus.source_label}
              </span>
            ) : null}
          </div>
          {isDownloading ? (
            <span className="shrink-0 font-mono tabular-nums text-sky-800">
              {formatBytes(updateInstallStatus.downloaded_bytes)}
              {updateInstallStatus.total_bytes > 0
                ? ` / ${formatBytes(updateInstallStatus.total_bytes)}`
                : ""}
              {updateInstallStatus.speed_bps > 0
                ? ` · ${formatBytes(updateInstallStatus.speed_bps)}/s`
                : ""}
            </span>
          ) : (
            <span className="shrink-0 text-sky-800">
              校验完成后由你确认重启，不会强制中断当前操作
            </span>
          )}
        </div>
      </div>
    );
  };

  const renderSelfUpdateFeedback = () => {
    if (!updateInstallStatus || (!isSelfUpdateFailed && !isSelfUpdateCancelled)) return null;

    return (
      <div
        data-testid="card-self-update-feedback"
        className={cn(
          "flex flex-wrap items-center justify-between gap-2.5 rounded-xl border px-3.5 py-2.5 text-[12px]",
          isSelfUpdateFailed
            ? "border-red-200 bg-red-50 text-red-700"
            : "border-amber-200 bg-amber-50 text-amber-800"
        )}
      >
        <div className="flex min-w-0 items-start gap-2">
          {isSelfUpdateFailed ? (
            <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-red-600" />
          ) : (
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
          )}
          <span className="min-w-0 break-words">
            {isSelfUpdateFailed
              ? updateInstallStatus.error || updateInstallStatus.message || "在线升级失败，请重试"
              : updateInstallStatus.message || "已取消本次在线升级"}
          </span>
        </div>

        {canRetrySelfUpdate ? (
          <button
            type="button"
            data-testid="btn-retry-self-update"
            disabled={installUpdateMutation.isPending}
            onClick={handleStartSelfUpdate}
            className={cn(
              "inline-flex h-7 shrink-0 items-center gap-1 rounded-md border bg-white px-2.5 text-[11.5px] font-medium transition-colors disabled:opacity-50",
              isSelfUpdateFailed
                ? "border-red-200 text-red-700 hover:bg-red-50"
                : "border-amber-300 text-amber-900 hover:bg-amber-50"
            )}
          >
            {installUpdateMutation.isPending ? (
              <Loader2 className="h-3 w-3 animate-spin" />
            ) : (
              <RefreshCw className="h-3 w-3" />
            )}
            <span>重试升级</span>
          </button>
        ) : null}
      </div>
    );
  };
  const savedRecordingsDir = settingsQuery.data?.recordings_dir ?? "";
  const currentVersionTag = formatVersionTag(
    effectiveUpdateResult?.current_version ?? updateInstallStatus?.latest_check?.current_version
  );
  const defaultRecordingsDir = settingsQuery.data?.default_recordings_dir ?? "";
  const defaultAsrModelsDir = settingsQuery.data?.default_asr_models_dir ?? "";
  const savedAsrModelsDir = (
    settingsQuery.data?.asr_models_dir ||
    settingsQuery.data?.default_asr_models_dir ||
    ""
  ).trim();
  const isRecordingsDirDirty = Boolean(
    form && settingsQuery.data && form.recordings_dir.trim() !== savedRecordingsDir
  );
  const isAsrModelsDirDirty = Boolean(
    form && settingsQuery.data && form.asr_models_dir.trim() !== savedAsrModelsDir
  );
  const canResetDefaultDir = Boolean(
    form && defaultRecordingsDir && form.recordings_dir.trim() !== defaultRecordingsDir
  );
  const canResetDefaultAsrDir = Boolean(
    form && defaultAsrModelsDir && form.asr_models_dir.trim() !== defaultAsrModelsDir
  );
  const parsedHotwordsCount = form ? parseHotwordsInput(form.asr_hotwords_text).length : 0;

  const isModelDownloading = asrModelStatus?.download_state === "downloading";
  const isAllModelWeightsReady = Boolean(asrModelStatus?.qwen_ready && asrModelStatus?.vad_ready);
  const isModelFullyReady = Boolean(isAllModelWeightsReady && asrModelStatus?.mlx_installed);
  const isOnlyMissingVad = Boolean(asrModelStatus?.qwen_ready && !asrModelStatus?.vad_ready);
  const isModelFailed = asrModelStatus?.download_state === "failed";
  const isModelCancelled = asrModelStatus?.download_state === "cancelled";

  return (
    <div className="flex h-full min-h-0 flex-col bg-surface-app">
      {/* Header */}
      <header className="flex h-[52px] shrink-0 items-center justify-between border-b border-line bg-surface-panel px-5">
        <div className="flex items-center gap-2.5">
          <SettingsIcon className="h-4 w-4 text-ink-secondary" />
          <h1 className="text-[14.5px] font-semibold text-ink">系统设置与环境自检</h1>
        </div>
        {selfCheck ? (
          <span
            className={cn(
              "inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11.5px] font-medium",
              selfCheck.ok
                ? "bg-emerald-100 text-emerald-800"
                : "bg-amber-100 text-amber-800"
            )}
          >
            {selfCheck.ok ? (
              <CheckCircle2 className="h-3.5 w-3.5" />
            ) : (
              <AlertTriangle className="h-3.5 w-3.5" />
            )}
            <span>
              {selfCheck.ok ? "本机环境就绪" : "存在待处理环境项"} ·{" "}
              {selfCheck.mode === "sim" ? "模拟模式" : "真实模式"}
            </span>
          </span>
        ) : null}
      </header>

      {/* Main Scroll Area */}
      <div className="min-h-0 flex-1 overflow-y-auto p-5">
        <div className="mx-auto max-w-4xl space-y-6">
          {/* 0. App Version & GitHub Releases Update Checker */}
          <section
            data-testid="section-app-update"
            className="rounded-xl border border-line bg-surface-panel p-5 shadow-sm"
          >
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line pb-3">
              <div className="flex flex-wrap items-center gap-2">
                <ArrowUpCircle className="h-4 w-4 text-ink-secondary" />
                <h2 className="text-[14px] font-semibold text-ink">软件版本与检查更新</h2>
                <span
                  data-testid="badge-app-version"
                  className="rounded-md bg-surface-muted px-2 py-0.5 font-mono text-[11px] font-semibold text-ink"
                >
                  {currentVersionTag}
                </span>
                {isUpToDate ? (
                  <span
                    data-testid="badge-up-to-date"
                    className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
                  >
                    <CheckCircle2 className="h-3 w-3" />
                    <span>已是最新版本</span>
                  </span>
                ) : null}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  data-testid="btn-check-update"
                  disabled={checkUpdateMutation.isPending || isSelfUpdateActive}
                  onClick={() => checkUpdateMutation.mutate(undefined)}
                  className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg bg-zinc-900 px-3 text-[12px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:opacity-50"
                >
                  {checkUpdateMutation.isPending ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <RefreshCw className="h-3.5 w-3.5" />
                  )}
                  <span>检查更新</span>
                </button>
              </div>
            </div>

            <label className="mt-3 flex cursor-pointer items-center justify-between gap-3 rounded-xl border border-line bg-surface-elevated/60 px-3.5 py-2.5">
              <span className="text-[12.5px] font-medium text-ink">
                发现新版本时自动下载更新
              </span>
              <input
                type="checkbox"
                data-testid="toggle-auto-download-updates"
                disabled={toggleAutoDownloadMutation.isPending || settingsQuery.isLoading}
                checked={autoDownloadUpdates}
                onChange={(e) => toggleAutoDownloadMutation.mutate(e.target.checked)}
                className="h-4 w-4 shrink-0 accent-zinc-900"
              />
            </label>

            {hasUpdatePanelContent ? (
              <div className="mt-3 space-y-3">
                {effectiveUpdateResult ? (
                  effectiveUpdateResult.has_update ? (
                    <div
                      data-testid="card-update-available"
                      className="space-y-3 rounded-xl border border-emerald-200 bg-emerald-50/80 p-4"
                    >
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div>
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="inline-flex items-center gap-1 text-[13px] font-semibold text-emerald-950">
                              <CheckCircle2 className="h-4 w-4 text-emerald-600" />
                              <span>
                                发现新版本 {formatVersionTag(effectiveUpdateResult.latest_version)}
                              </span>
                            </span>
                            {effectiveUpdateResult.release_name &&
                            effectiveUpdateResult.release_name !==
                              effectiveUpdateResult.latest_version &&
                            effectiveUpdateResult.release_name !==
                              formatVersionTag(effectiveUpdateResult.latest_version) ? (
                              <span className="rounded bg-emerald-100 px-2 py-0.5 text-[11px] font-medium text-emerald-800">
                                {effectiveUpdateResult.release_name}
                              </span>
                            ) : null}
                          </div>
                          <div className="mt-1 flex flex-wrap items-center gap-2 text-[11.5px] text-emerald-800/90">
                            {effectiveUpdateResult.published_at ? (
                              <span>
                                发布时间：{formatShanghaiTime(effectiveUpdateResult.published_at)}
                              </span>
                            ) : null}
                            {effectiveUpdateResult.update_kind === "patch" &&
                            effectiveUpdateResult.patch_size_bytes ? (
                              <span
                                data-testid="badge-update-kind-patch"
                                className="inline-flex items-center rounded-md border border-emerald-300/80 bg-emerald-100/90 px-2 py-0.5 font-mono text-[11px] font-medium text-emerald-900"
                              >
                                增量更新 · {formatBytes(effectiveUpdateResult.patch_size_bytes)}
                              </span>
                            ) : effectiveUpdateResult.asset_name ? (
                              <span className="font-mono">
                                {effectiveUpdateResult.asset_name}
                                {effectiveUpdateResult.asset_size_bytes
                                  ? ` (${formatBytes(effectiveUpdateResult.asset_size_bytes)})`
                                  : ""}
                              </span>
                            ) : null}
                          </div>
                        </div>
                        <span className="rounded-full bg-emerald-600 px-2.5 py-0.5 text-[11px] font-medium text-white">
                          有新版本
                        </span>
                      </div>

                      {effectiveUpdateResult.release_notes ? (
                        <div
                          data-testid="update-release-notes"
                          className="max-h-48 overflow-y-auto whitespace-pre-wrap rounded-lg border border-emerald-200/80 bg-white/90 p-3 text-[12px] leading-relaxed text-ink-secondary"
                        >
                          {effectiveUpdateResult.release_notes}
                        </div>
                      ) : null}

                      {isSelfUpdateActive ? (
                        renderSelfUpdateProgress()
                      ) : isSelfUpdateReadyToRestart ? (
                        renderSelfUpdateReadyToRestart()
                      ) : (
                        <>
                          {renderSelfUpdateFeedback()}

                          <div className="space-y-2">
                            <div className="flex flex-wrap items-center gap-2">
                              {effectiveUpdateResult.can_self_update ? (
                                <>
                                  <button
                                    type="button"
                                    data-testid="btn-self-update"
                                    disabled={installUpdateMutation.isPending}
                                    onClick={handleStartSelfUpdate}
                                    className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-emerald-700 px-3 text-[12px] font-medium text-white shadow-sm transition-colors hover:bg-emerald-800 disabled:opacity-50"
                                  >
                                    {installUpdateMutation.isPending ? (
                                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                    ) : (
                                      <Sparkles className="h-3.5 w-3.5" />
                                    )}
                                    <span>在线下载更新</span>
                                  </button>
                                  {effectiveUpdateResult.release_url ? (
                                    <button
                                      type="button"
                                      data-testid="btn-open-release-page"
                                      disabled={openExternalMutation.isPending}
                                      onClick={() =>
                                        openExternalMutation.mutate(
                                          effectiveUpdateResult.release_url!
                                        )
                                      }
                                      className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-emerald-300 bg-white px-3 text-[12px] font-medium text-emerald-900 transition-colors hover:bg-emerald-50 disabled:opacity-50"
                                    >
                                      <ExternalLink className="h-3.5 w-3.5" />
                                      <span>查看更新日志</span>
                                    </button>
                                  ) : null}
                                </>
                              ) : (
                                <>
                                  {effectiveUpdateResult.download_url ? (
                                    <button
                                      type="button"
                                      data-testid="btn-download-dmg"
                                      disabled={openExternalMutation.isPending}
                                      onClick={() =>
                                        openExternalMutation.mutate(
                                          effectiveUpdateResult.download_url!
                                        )
                                      }
                                      className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-emerald-700 px-3 text-[12px] font-medium text-white shadow-sm transition-colors hover:bg-emerald-800 disabled:opacity-50"
                                    >
                                      <Download className="h-3.5 w-3.5" />
                                      <span>下载新版 .dmg</span>
                                    </button>
                                  ) : null}
                                  {effectiveUpdateResult.release_url ? (
                                    <button
                                      type="button"
                                      data-testid="btn-open-release-page"
                                      disabled={openExternalMutation.isPending}
                                      onClick={() =>
                                        openExternalMutation.mutate(
                                          effectiveUpdateResult.release_url!
                                        )
                                      }
                                      className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-emerald-300 bg-white px-3 text-[12px] font-medium text-emerald-900 transition-colors hover:bg-emerald-50 disabled:opacity-50"
                                    >
                                      <ExternalLink className="h-3.5 w-3.5" />
                                      <span>打开 Release 页面</span>
                                    </button>
                                  ) : null}
                                </>
                              )}
                            </div>

                            {!effectiveUpdateResult.can_self_update && selfUpdateDisabledReason ? (
                              <p
                                data-testid="text-self-update-reason"
                                className="text-[11.5px] text-emerald-900/75"
                              >
                                {selfUpdateDisabledReason}
                              </p>
                            ) : null}
                          </div>
                        </>
                      )}
                    </div>
                  ) : showNonLatestStatusCard ? (
                    <div
                      data-testid="card-update-status"
                      className={cn(
                        "flex items-start gap-2 rounded-xl border px-3.5 py-2.5 text-[12px]",
                        effectiveUpdateResult.error
                          ? "border-red-200 bg-red-50 text-red-700"
                          : "border-amber-200 bg-amber-50/70 text-amber-800"
                      )}
                    >
                      {effectiveUpdateResult.error ? (
                        <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-red-600" />
                      ) : (
                        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                      )}
                      <div className="min-w-0">
                        <span>
                          {effectiveUpdateResult.message ||
                            effectiveUpdateResult.error ||
                            "已完成更新检测"}
                        </span>
                        {effectiveUpdateResult.error &&
                        effectiveUpdateResult.message &&
                        !effectiveUpdateResult.message.includes(effectiveUpdateResult.error) ? (
                          <span className="ml-1.5 font-mono text-[11px] opacity-80">
                            ({effectiveUpdateResult.error})
                          </span>
                        ) : null}
                      </div>
                    </div>
                  ) : null
                ) : null}

                {!effectiveUpdateResult?.has_update
                  ? isSelfUpdateActive
                    ? renderSelfUpdateProgress()
                    : isSelfUpdateReadyToRestart
                      ? renderSelfUpdateReadyToRestart()
                      : renderSelfUpdateFeedback()
                  : null}
              </div>
            ) : null}
          </section>

          {/* 1. Storage & Recording Parameters */}
          <section className="rounded-xl border border-line bg-surface-panel p-5 shadow-sm">
            <div className="flex items-center gap-2 border-b border-line pb-3">
              <FolderCog className="h-4 w-4 text-ink-secondary" />
              <div>
                <h2 className="text-[14px] font-semibold text-ink">存储与录制参数</h2>
                <p className="text-[12px] text-ink-muted">
                  配置本地原画录像根目录、默认切片模式、防误触保护与磁盘安全阈值
                </p>
              </div>
            </div>

            {settingsQuery.isLoading || !form ? (
              <div className="flex items-center gap-2 py-8 text-[12.5px] text-ink-muted">
                <Loader2 className="h-4 w-4 animate-spin" />
                <span>正在读取配置…</span>
              </div>
            ) : (
              <form onSubmit={handleSaveSettings} className="mt-4 space-y-4">
                <div>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <label
                      htmlFor="recordings-dir"
                      className="block text-[12.5px] font-medium text-ink"
                    >
                      录像保存根目录
                    </label>
                    {isRecordingsDirDirty ? (
                      <span
                        data-testid="badge-recordings-dir-dirty"
                        className="inline-flex items-center gap-1 rounded-full border border-amber-300 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800"
                      >
                        <AlertTriangle className="h-3 w-3" />
                        <span>待保存</span>
                      </span>
                    ) : null}
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center gap-2">
                    <input
                      id="recordings-dir"
                      data-testid="input-recordings-dir"
                      type="text"
                      value={form.recordings_dir}
                      onChange={(e) => {
                        setForm({ ...form, recordings_dir: e.target.value });
                        setSaveMessage(null);
                      }}
                      className={cn(
                        "h-9 min-w-[240px] flex-1 rounded-lg border bg-surface-elevated px-3 font-mono text-[12.5px] text-ink outline-none focus:border-accent focus:bg-white",
                        isRecordingsDirDirty ? "border-amber-400 bg-amber-50/40" : "border-line"
                      )}
                    />
                    <button
                      type="button"
                      data-testid="btn-pick-directory"
                      disabled={pickDirectoryMutation.isPending}
                      onClick={() => pickDirectoryMutation.mutate()}
                      className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border border-line-strong bg-white px-3 text-[12px] font-medium text-ink transition-colors hover:bg-surface-elevated disabled:opacity-50"
                    >
                      {pickDirectoryMutation.isPending ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <FolderSearch className="h-3.5 w-3.5" />
                      )}
                      <span>选择文件夹…</span>
                    </button>
                    <button
                      type="button"
                      data-testid="btn-open-recordings-dir"
                      disabled={openRecordingsDirMutation.isPending}
                      onClick={() => openRecordingsDirMutation.mutate()}
                      title="在 macOS Finder 中打开当前已保存的录像根目录"
                      className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border border-line bg-surface-elevated px-3 text-[12px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:bg-white hover:text-ink disabled:opacity-50"
                    >
                      {openRecordingsDirMutation.isPending ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <FolderOpen className="h-3.5 w-3.5" />
                      )}
                      <span>打开目录</span>
                    </button>
                    <button
                      type="button"
                      data-testid="btn-reset-default-dir"
                      disabled={!canResetDefaultDir}
                      onClick={() => {
                        if (!defaultRecordingsDir) return;
                        setForm({ ...form, recordings_dir: defaultRecordingsDir });
                        setSaveMessage(null);
                        toast.info("已回填默认目录，点击下方保存生效");
                      }}
                      title={
                        defaultRecordingsDir
                          ? `恢复默认路径：${defaultRecordingsDir}`
                          : "当前已是默认路径"
                      }
                      className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border border-line bg-surface-elevated px-3 text-[12px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:bg-white hover:text-ink disabled:cursor-not-allowed disabled:opacity-45"
                    >
                      <RotateCcw className="h-3.5 w-3.5" />
                      <span>恢复默认</span>
                    </button>
                  </div>
                  {isRecordingsDirDirty ? (
                    <p className="mt-1.5 flex items-center gap-1.5 text-[11.5px] font-medium text-amber-800">
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
                      <span>
                        已修改目录但尚未保存，请点击下方「保存设置」生效（历史场次仍保留原目录不受影响）
                      </span>
                    </p>
                  ) : (
                    <p className="mt-1 text-[11.5px] text-ink-muted">
                      所有新场次的母带（raw/*.flv）与独立切片（clips/*.mp4）均落盘于该目录；修改后仅影响新场次
                    </p>
                  )}
                </div>

                {/* Slice mode selector */}
                <div>
                  <span className="block text-[12.5px] font-medium text-ink">默认切片模式</span>
                  <div className="mt-1.5 grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                    {(
                      [
                        {
                          value: "copy",
                          title: "极速无损模式（copy）",
                          desc: "FFmpeg 流复制，零画质损耗、秒级出片，自动向关键帧对齐",
                        },
                        {
                          value: "smart_cut",
                          title: "帧级精准模式（smart_cut）",
                          desc: "已支持 Apple Silicon VideoToolbox 硬件编码精准对齐边界，无首尾冗余帧",
                        },
                      ] as const
                    ).map((opt) => {
                      const active = form.slice_mode === opt.value;
                      return (
                        <button
                          key={opt.value}
                          type="button"
                          onClick={() => setForm({ ...form, slice_mode: opt.value })}
                          className={cn(
                            "rounded-xl border p-3 text-left transition-colors",
                            active
                              ? "border-zinc-900 bg-zinc-900 text-white"
                              : "border-line bg-surface-elevated hover:border-line-strong"
                          )}
                        >
                          <div className="flex items-center gap-1.5 text-[12.5px] font-semibold">
                            {opt.value === "smart_cut" ? (
                              <Sparkles className="h-3.5 w-3.5 shrink-0" />
                            ) : null}
                            <span>{opt.title}</span>
                          </div>
                          <div
                            className={cn(
                              "mt-1 text-[11.5px] leading-relaxed",
                              active ? "text-zinc-300" : "text-ink-muted"
                            )}
                          >
                            {opt.desc}
                          </div>
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* Numeric params */}
                <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 lg:grid-cols-4">
                  <div>
                    <label
                      htmlFor="min-clip-sec"
                      className="block text-[12px] font-medium text-ink"
                    >
                      最短切片保护（秒）
                    </label>
                    <input
                      id="min-clip-sec"
                      type="number"
                      step="0.5"
                      min="0.5"
                      max="10"
                      value={form.min_clip_sec}
                      onChange={(e) => setForm({ ...form, min_clip_sec: e.target.value })}
                      className="mt-1.5 h-9 w-full rounded-lg border border-line bg-surface-elevated px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent focus:bg-white"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="prebuffer-gop-sec"
                      className="block text-[12px] font-medium text-ink"
                    >
                      GOP 预缓冲（秒）
                    </label>
                    <input
                      id="prebuffer-gop-sec"
                      type="number"
                      step="0.5"
                      min="1"
                      max="10"
                      value={form.prebuffer_gop_sec}
                      onChange={(e) => setForm({ ...form, prebuffer_gop_sec: e.target.value })}
                      className="mt-1.5 h-9 w-full rounded-lg border border-line bg-surface-elevated px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent focus:bg-white"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="disk-warn-gb"
                      className="block text-[12px] font-medium text-ink"
                    >
                      磁盘告警阈值（GB）
                    </label>
                    <input
                      id="disk-warn-gb"
                      type="number"
                      step="0.5"
                      min="0.5"
                      value={form.disk_warn_gb}
                      onChange={(e) => setForm({ ...form, disk_warn_gb: e.target.value })}
                      className="mt-1.5 h-9 w-full rounded-lg border border-line bg-surface-elevated px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent focus:bg-white"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="disk-stop-gb"
                      className="block text-[12px] font-medium text-ink"
                    >
                      磁盘硬停阈值（GB）
                    </label>
                    <input
                      id="disk-stop-gb"
                      type="number"
                      step="0.2"
                      min="0.2"
                      value={form.disk_stop_gb}
                      onChange={(e) => setForm({ ...form, disk_stop_gb: e.target.value })}
                      className="mt-1.5 h-9 w-full rounded-lg border border-line bg-surface-elevated px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent focus:bg-white"
                    />
                  </div>
                </div>

                {/* Raw retention policy */}
                <div className="rounded-xl border border-line bg-surface-elevated/60 p-3.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <label
                        htmlFor="raw-retention-days"
                        className="block text-[12.5px] font-medium text-ink"
                      >
                        自动清理过期母带（天）
                      </label>
                      <p className="mt-0.5 text-[11.5px] text-ink-muted">
                        服务启动时自动清理超过设定天数的历史 raw/*.flv 母带，保留全部切片与已导出母带 MP4
                      </p>
                    </div>
                  </div>

                  <div className="mt-2.5 flex flex-wrap items-center gap-2">
                    <div className="flex flex-wrap items-center gap-1.5">
                      {RETENTION_PRESETS.map((preset) => {
                        const active = Number(form.raw_retention_days) === preset.days;
                        return (
                          <button
                            key={preset.days}
                            type="button"
                            data-testid={`btn-retention-${preset.days}`}
                            onClick={() =>
                              setForm({ ...form, raw_retention_days: String(preset.days) })
                            }
                            className={cn(
                              "h-8 rounded-full border px-3 text-[12px] font-medium transition-colors",
                              active
                                ? "border-zinc-900 bg-zinc-900 text-white"
                                : "border-line bg-white text-ink-secondary hover:border-line-strong hover:text-ink"
                            )}
                          >
                            {preset.label}
                          </button>
                        );
                      })}
                    </div>

                    <div className="flex items-center gap-1.5 border-l border-line pl-2.5">
                      <span className="text-[11.5px] text-ink-muted">自定义</span>
                      <input
                        id="raw-retention-days"
                        data-testid="input-raw-retention-days"
                        type="number"
                        min="0"
                        max="3650"
                        step="1"
                        value={form.raw_retention_days}
                        onChange={(e) => setForm({ ...form, raw_retention_days: e.target.value })}
                        className="h-8 w-20 rounded-lg border border-line bg-white px-2 font-mono text-[12px] tabular-nums text-ink outline-none focus:border-accent"
                      />
                      <span className="text-[11.5px] text-ink-muted">天（0 = 仅手动）</span>
                    </div>
                  </div>
                </div>

                {/* Toggle: auto_export_tail */}
                <label className="flex cursor-pointer items-center justify-between rounded-xl border border-line bg-surface-elevated/60 px-3.5 py-2.5">
                  <div>
                    <div className="text-[12.5px] font-medium text-ink">停录自动导出尾段</div>
                    <div className="text-[11.5px] text-ink-muted">
                      点击停止录制或主播下播时，自动导出从当前切点至结束时刻的最后一段素材
                    </div>
                  </div>
                  <input
                    type="checkbox"
                    checked={form.auto_export_tail}
                    onChange={(e) => setForm({ ...form, auto_export_tail: e.target.checked })}
                    className="h-4 w-4 accent-zinc-900"
                  />
                </label>

                {/* Offline High-Precision Subtitle Recognition (Qwen3-ASR) */}
                <div
                  data-testid="section-asr-settings"
                  className="space-y-4 rounded-xl border border-line bg-surface-elevated/40 p-4"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line/80 pb-2.5">
                    <div className="flex items-center gap-2">
                      <Captions className="h-4 w-4 text-ink-secondary" />
                      <div>
                        <h3 className="text-[13px] font-semibold text-ink">
                          离线高精度字幕识别（Qwen3-ASR）
                        </h3>
                        <p className="text-[11.5px] text-ink-muted">
                          纯本机 Apple Silicon MLX 离线推理，支持切片与整场生成 .SRT / .TXT 字幕及点击跳转
                        </p>
                      </div>
                    </div>
                    <span
                      data-testid="badge-asr-provider-mode"
                      className="inline-flex shrink-0 items-center rounded-full border border-line-strong bg-white px-2.5 py-0.5 text-[11px] font-medium text-ink-secondary"
                    >
                      当前引擎：本地 MLX（预留在线 API 扩展位）
                    </span>
                  </div>

                  {/* ASR Models Directory */}
                  <div>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label
                        htmlFor="asr-models-dir"
                        className="block text-[12.5px] font-medium text-ink"
                      >
                        语音模型目录（asr_models_dir）
                      </label>
                      {isAsrModelsDirDirty ? (
                        <span
                          data-testid="badge-asr-models-dir-dirty"
                          className="inline-flex items-center gap-1 rounded-full border border-amber-300 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800"
                        >
                          <AlertTriangle className="h-3 w-3" />
                          <span>待保存</span>
                        </span>
                      ) : null}
                    </div>
                    <div className="mt-1.5 flex flex-wrap items-center gap-2">
                      <input
                        id="asr-models-dir"
                        data-testid="input-asr-models-dir"
                        type="text"
                        value={form.asr_models_dir}
                        onChange={(e) => {
                          setForm({ ...form, asr_models_dir: e.target.value });
                          setSaveMessage(null);
                        }}
                        placeholder={defaultAsrModelsDir || "~/.live-stream-cut/models"}
                        className={cn(
                          "h-9 min-w-[240px] flex-1 rounded-lg border bg-white px-3 font-mono text-[12.5px] text-ink outline-none focus:border-accent",
                          isAsrModelsDirDirty ? "border-amber-400 bg-amber-50/40" : "border-line"
                        )}
                      />
                      <button
                        type="button"
                        data-testid="btn-pick-asr-dir"
                        disabled={pickAsrModelsDirMutation.isPending}
                        onClick={() => pickAsrModelsDirMutation.mutate(form.asr_models_dir)}
                        className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border border-line-strong bg-white px-3 text-[12px] font-medium text-ink transition-colors hover:bg-surface-elevated disabled:opacity-50"
                      >
                        {pickAsrModelsDirMutation.isPending ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <FolderSearch className="h-3.5 w-3.5" />
                        )}
                        <span>选择文件夹…</span>
                      </button>
                      <button
                        type="button"
                        data-testid="btn-reset-default-asr-dir"
                        disabled={!canResetDefaultAsrDir}
                        onClick={() => {
                          if (!defaultAsrModelsDir) return;
                          setForm({ ...form, asr_models_dir: defaultAsrModelsDir });
                          setSaveMessage(null);
                          toast.info("已回填默认模型目录，点击下方保存生效");
                        }}
                        title={
                          defaultAsrModelsDir
                            ? `恢复默认路径：${defaultAsrModelsDir}`
                            : "当前已是默认路径"
                        }
                        className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border border-line bg-white px-3 text-[12px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:cursor-not-allowed disabled:opacity-45"
                      >
                        <RotateCcw className="h-3.5 w-3.5" />
                        <span>恢复默认</span>
                      </button>
                    </div>
                    {isAsrModelsDirDirty ? (
                      <p className="mt-1.5 flex items-center gap-1.5 text-[11.5px] font-medium text-amber-800">
                        <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
                        <span>请先点击底部保存设置后再下载到新目录</span>
                      </p>
                    ) : (
                      <p className="mt-1 text-[11.5px] text-ink-muted">
                        默认自动检测本机已有模型目录，缺失时可直接在下方一键下载，无需手工搬运权重
                      </p>
                    )}
                  </div>

                  {/* Live Local Model Status & One-Click Download Panel */}
                  <div data-testid="panel-asr-models" className="space-y-2.5">
                    {asrModelStatusQuery.isLoading && !asrModelStatus ? (
                      <div className="flex items-center gap-2 rounded-xl border border-line bg-white px-3.5 py-3 text-[12px] text-ink-muted">
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        <span>正在检测本地语音模型状态…</span>
                      </div>
                    ) : asrModelStatusQuery.isError && !asrModelStatus ? (
                      <div className="flex items-center justify-between gap-2 rounded-xl border border-red-200 bg-red-50 px-3.5 py-3 text-[12px] text-red-700">
                        <span>检测本地模型状态失败，请稍后重试</span>
                        <button
                          type="button"
                          onClick={() => void asrModelStatusQuery.refetch()}
                          className="inline-flex h-7 items-center gap-1 rounded-md border border-red-200 bg-white px-2.5 text-[11.5px] font-medium text-red-700 hover:bg-red-50"
                        >
                          <RefreshCw className="h-3 w-3" />
                          <span>重试</span>
                        </button>
                      </div>
                    ) : asrModelStatus ? (
                      <>
                        {isModelFullyReady ? (
                          <div
                            data-testid="card-asr-models-ready"
                            className="rounded-xl border border-emerald-200 bg-emerald-50/80 px-3.5 py-3"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex items-center gap-2">
                                <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
                                <span className="text-[12.5px] font-semibold text-emerald-900">
                                  本地模型已就绪 ·{" "}
                                  <code className="font-mono">{FIXED_ASR_MODEL_NAME}</code> +{" "}
                                  <code className="font-mono">Silero VAD</code>
                                </span>
                              </div>
                              <span className="inline-flex items-center rounded-full bg-emerald-100 px-2.5 py-0.5 text-[11px] font-medium text-emerald-800">
                                开箱可用
                              </span>
                            </div>
                            <p className="mt-1 text-[11.5px] text-emerald-800/90">
                              固定使用本地高精度 1.7B 模型 + Silero VAD 句级切分，离线转写准确度优先
                              {asrModelStatus.total_bytes > 0
                                ? `（已占用 ${formatBytes(asrModelStatus.total_bytes)}）`
                                : ""}
                            </p>
                          </div>
                        ) : isModelDownloading ? (
                          <div
                            data-testid="card-asr-models-downloading"
                            className="space-y-3 rounded-xl border border-sky-200 bg-sky-50/60 p-3.5"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex items-center gap-2">
                                <Loader2 className="h-4 w-4 shrink-0 animate-spin text-sky-600" />
                                <span className="text-[12.5px] font-semibold text-sky-950">
                                  正在下载本地模型权重
                                </span>
                              </div>
                              <div className="flex items-center gap-2.5">
                                <span
                                  data-testid="asr-download-percent"
                                  className="font-mono text-[12.5px] font-semibold tabular-nums text-sky-900"
                                >
                                  {asrModelStatus.percent.toFixed(1)}%
                                </span>
                                <button
                                  type="button"
                                  data-testid="btn-cancel-asr-download"
                                  disabled={cancelAsrDownloadMutation.isPending}
                                  onClick={() => cancelAsrDownloadMutation.mutate()}
                                  className="inline-flex h-7 items-center gap-1 rounded-md border border-sky-300 bg-white px-2.5 text-[11.5px] font-medium text-sky-900 transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:opacity-50"
                                >
                                  {cancelAsrDownloadMutation.isPending ? (
                                    <Loader2 className="h-3 w-3 animate-spin" />
                                  ) : (
                                    <X className="h-3 w-3" />
                                  )}
                                  <span>取消下载</span>
                                </button>
                              </div>
                            </div>

                            <div className="h-2 w-full overflow-hidden rounded-full bg-sky-100">
                              <div
                                data-testid="asr-download-progress-bar"
                                className="h-full rounded-full bg-sky-600 transition-[width] duration-300 ease-out"
                                style={{
                                  width: `${Math.min(100, Math.max(0, asrModelStatus.percent))}%`,
                                }}
                              />
                            </div>

                            <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px] text-sky-900/90">
                              <span className="truncate">
                                {asrModelStatus.message || "正在下载模型文件…"}
                              </span>
                              <span className="shrink-0 font-mono tabular-nums text-sky-800">
                                {formatBytes(asrModelStatus.downloaded_bytes)}
                                {asrModelStatus.total_bytes > 0
                                  ? ` / ${formatBytes(asrModelStatus.total_bytes)}`
                                  : ""}
                              </span>
                            </div>

                            <div className="flex flex-wrap items-center gap-2 pt-0.5 text-[11px]">
                              <span
                                className={cn(
                                  "inline-flex items-center gap-1 rounded-md border px-2 py-0.5 font-mono",
                                  asrModelStatus.qwen_ready
                                    ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                                    : "border-sky-200 bg-white/80 text-sky-900"
                                )}
                              >
                                {asrModelStatus.qwen_ready ? (
                                  <CheckCircle2 className="h-3 w-3 text-emerald-600" />
                                ) : (
                                  <Loader2 className="h-3 w-3 animate-spin text-sky-600" />
                                )}
                                <span>
                                  {FIXED_ASR_MODEL_NAME} ·{" "}
                                  {asrModelStatus.qwen_ready ? "已就绪" : "下载中"}
                                </span>
                              </span>
                              <span
                                className={cn(
                                  "inline-flex items-center gap-1 rounded-md border px-2 py-0.5 font-mono",
                                  asrModelStatus.vad_ready
                                    ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                                    : "border-sky-200 bg-white/80 text-sky-900"
                                )}
                              >
                                {asrModelStatus.vad_ready ? (
                                  <CheckCircle2 className="h-3 w-3 text-emerald-600" />
                                ) : (
                                  <Loader2 className="h-3 w-3 animate-spin text-sky-600" />
                                )}
                                <span>
                                  Silero VAD · {asrModelStatus.vad_ready ? "已就绪" : "下载中"}
                                </span>
                              </span>
                            </div>
                          </div>
                        ) : (
                          <div
                            data-testid="card-asr-models-missing"
                            className="space-y-3 rounded-xl border border-line bg-white p-3.5"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex items-center gap-2">
                                <span className="text-[12.5px] font-medium text-ink">
                                  本地模型状态
                                </span>
                                <span className="rounded-md bg-zinc-900 px-2 py-0.5 font-mono text-[11px] font-semibold text-white">
                                  {FIXED_ASR_MODEL_NAME}
                                </span>
                              </div>
                              <button
                                type="button"
                                disabled={asrModelStatusQuery.isFetching}
                                onClick={() => void asrModelStatusQuery.refetch()}
                                className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-surface-elevated px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
                              >
                                <RefreshCw
                                  className={cn(
                                    "h-3 w-3",
                                    asrModelStatusQuery.isFetching && "animate-spin"
                                  )}
                                />
                                <span>刷新状态</span>
                              </button>
                            </div>

                            {/* Individual model readiness pills */}
                            <div className="flex flex-wrap items-center gap-2 text-[11.5px]">
                              <span
                                data-testid="status-qwen-model"
                                className={cn(
                                  "inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 font-medium",
                                  asrModelStatus.qwen_ready
                                    ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                                    : "border-amber-200 bg-amber-50 text-amber-800"
                                )}
                              >
                                {asrModelStatus.qwen_ready ? (
                                  <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600" />
                                ) : (
                                  <AlertTriangle className="h-3.5 w-3.5 text-amber-600" />
                                )}
                                <span className="font-mono">{FIXED_ASR_MODEL_NAME}</span>
                                <span>{asrModelStatus.qwen_ready ? "已就绪" : "缺失"}</span>
                              </span>
                              <span
                                data-testid="status-vad-model"
                                className={cn(
                                  "inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 font-medium",
                                  asrModelStatus.vad_ready
                                    ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                                    : "border-amber-200 bg-amber-50 text-amber-800"
                                )}
                              >
                                {asrModelStatus.vad_ready ? (
                                  <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600" />
                                ) : (
                                  <AlertTriangle className="h-3.5 w-3.5 text-amber-600" />
                                )}
                                <span className="font-mono">Silero VAD</span>
                                <span>{asrModelStatus.vad_ready ? "已就绪" : "缺失"}</span>
                              </span>
                            </div>

                            {/* Failed or cancelled feedback */}
                            {isModelFailed ? (
                              <div
                                data-testid="asr-download-error"
                                className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[11.5px] text-red-700"
                              >
                                <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-red-600" />
                                <span className="break-words">
                                  下载失败：
                                  {asrModelStatus.error ||
                                    asrModelStatus.message ||
                                    "网络连接异常，请重试"}
                                </span>
                              </div>
                            ) : isModelCancelled ? (
                              <div
                                data-testid="asr-download-cancelled"
                                className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[11.5px] text-amber-800"
                              >
                                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                                <span>
                                  模型下载已取消（已下载的文件分片已保留，可随时点击下方按钮断点续传）
                                </span>
                              </div>
                            ) : null}

                            {/* Action controls when weights are missing */}
                            {!isAllModelWeightsReady ? (
                              <div className="space-y-2.5 border-t border-line/70 pt-2.5">
                                {isAsrModelsDirDirty ? (
                                  <div
                                    data-testid="asr-dir-dirty-warning"
                                    className="flex items-center gap-1.5 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-[11.5px] font-medium text-amber-800"
                                  >
                                    <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
                                    <span>请先点击底部保存设置后再下载到新目录</span>
                                  </div>
                                ) : null}

                                <div className="flex flex-wrap items-center justify-between gap-3">
                                  <label className="inline-flex cursor-pointer items-center gap-2 text-[12px] text-ink-secondary">
                                    <input
                                      type="checkbox"
                                      data-testid="checkbox-asr-use-mirror"
                                      checked={useMirror}
                                      onChange={(e) => setUseMirror(e.target.checked)}
                                      className="h-3.5 w-3.5 accent-zinc-900"
                                    />
                                    <span>优先使用国内加速镜像（hf-mirror）</span>
                                  </label>

                                  <button
                                    type="button"
                                    data-testid="btn-download-asr-models"
                                    disabled={
                                      isAsrModelsDirDirty || startAsrDownloadMutation.isPending
                                    }
                                    onClick={() => startAsrDownloadMutation.mutate()}
                                    className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-3.5 text-[12px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:cursor-not-allowed disabled:opacity-50"
                                  >
                                    {startAsrDownloadMutation.isPending ? (
                                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                    ) : (
                                      <Download className="h-3.5 w-3.5" />
                                    )}
                                    <span>
                                      {isModelFailed || isModelCancelled
                                        ? "继续下载（断点续传）"
                                        : isOnlyMissingVad
                                          ? "一键补齐 Silero VAD（~2 MB）"
                                          : `一键下载模型（~${asrModelStatus.estimated_size_gb.toFixed(1)} GB，支持断点续传）`}
                                    </span>
                                  </button>
                                </div>
                              </div>
                            ) : null}
                          </div>
                        )}

                        {/* Gentle notice if mlx-audio runtime is not installed */}
                        {!asrModelStatus.mlx_installed ? (
                          <div
                            data-testid="notice-mlx-missing"
                            className="flex items-start gap-2 rounded-xl border border-amber-200/80 bg-amber-50/70 px-3.5 py-2.5 text-[11.5px] text-amber-900"
                          >
                            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                            <span>
                              未检测到 Apple Silicon{" "}
                              <code className="rounded bg-amber-100/80 px-1 py-0.5 font-mono text-[11px]">
                                mlx-audio
                              </code>{" "}
                              运行时（可在源码环境运行{" "}
                              <code className="rounded bg-amber-100/80 px-1 py-0.5 font-mono text-[11px]">
                                make install-asr
                              </code>{" "}
                              安装）
                            </span>
                          </div>
                        ) : null}
                      </>
                    ) : null}
                  </div>

                  {/* ASR Hotwords */}
                  <div>
                    <input
                      ref={hotwordsFileInputRef}
                      type="file"
                      accept=".txt,.csv,text/plain"
                      data-testid="input-import-hotwords-file"
                      onChange={(e) => void handleImportHotwordsFile(e)}
                      className="hidden"
                    />
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label
                        htmlFor="asr-hotwords"
                        className="block text-[12.5px] font-medium text-ink"
                      >
                        专有名词热词表
                      </label>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <button
                          type="button"
                          data-testid="btn-import-hotwords"
                          onClick={() => hotwordsFileInputRef.current?.click()}
                          className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-white px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink"
                        >
                          <Upload className="h-3 w-3" />
                          <span>导入词表 (.txt)</span>
                        </button>
                        <button
                          type="button"
                          data-testid="btn-export-hotwords"
                          disabled={parsedHotwordsCount === 0}
                          onClick={handleExportHotwords}
                          className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-white px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:cursor-not-allowed disabled:opacity-45"
                        >
                          <Download className="h-3 w-3" />
                          <span>导出词表</span>
                        </button>
                        <button
                          type="button"
                          data-testid="btn-clear-hotwords"
                          disabled={parsedHotwordsCount === 0}
                          onClick={handleClearHotwords}
                          className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-white px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:cursor-not-allowed disabled:opacity-45"
                        >
                          <Trash2 className="h-3 w-3" />
                          <span>清空</span>
                        </button>
                        <span
                          data-testid="asr-hotwords-count"
                          className={cn(
                            "rounded-md px-2 py-0.5 font-mono text-[11px] font-medium tabular-nums",
                            parsedHotwordsCount > MAX_ASR_HOTWORDS
                              ? "bg-red-100 text-red-700"
                              : "bg-surface-muted text-ink-secondary"
                          )}
                        >
                          {parsedHotwordsCount} / {MAX_ASR_HOTWORDS} 词条
                        </span>
                      </div>
                    </div>
                    <textarea
                      id="asr-hotwords"
                      data-testid="textarea-asr-hotwords"
                      rows={4}
                      value={form.asr_hotwords_text}
                      onChange={(e) => {
                        setForm({ ...form, asr_hotwords_text: e.target.value });
                        setSaveMessage(null);
                      }}
                      placeholder="每行一个或用逗号、顿号分隔，例如：直播间、高光切片、4K原画、降噪麦克风"
                      className={cn(
                        "mt-1.5 w-full resize-y rounded-lg border bg-white px-3 py-2 text-[12.5px] leading-relaxed text-ink placeholder:text-ink-muted outline-none focus:border-accent",
                        parsedHotwordsCount > MAX_ASR_HOTWORDS ? "border-red-400" : "border-line"
                      )}
                    />
                    <p className="mt-1 text-[11.5px] text-ink-muted">
                      上限为 {MAX_ASR_HOTWORDS} 个词条（非字数）；支持逗号、顿号、分号或换行分隔并自动去重，建议保持在 80~120 个易读错的品牌名、产品型号、人名或专业术语以获得最佳识别准确度
                    </p>
                  </div>

                  {/* Toggle: asr_auto_transcribe */}
                  <label className="flex cursor-pointer items-center justify-between gap-3 rounded-xl border border-line bg-white px-3.5 py-2.5">
                    <div>
                      <div className="text-[12.5px] font-medium text-ink">
                        切片导出后自动后台排队识别字幕
                      </div>
                      <div className="text-[11.5px] text-ink-muted">
                        默认关闭；按需串行识别、空闲 15 秒自动卸载模型释放显存，不影响直播录制与切段性能
                      </div>
                    </div>
                    <input
                      type="checkbox"
                      data-testid="checkbox-asr-auto-transcribe"
                      checked={form.asr_auto_transcribe}
                      onChange={(e) =>
                        setForm({ ...form, asr_auto_transcribe: e.target.checked })
                      }
                      className="h-4 w-4 shrink-0 accent-zinc-900"
                    />
                  </label>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
                  <div>
                    {saveMessage ? (
                      <span
                        className={cn(
                          "text-[12.5px] font-medium",
                          saveMessage.kind === "ok" ? "text-emerald-700" : "text-red-600"
                        )}
                      >
                        {saveMessage.text}
                      </span>
                    ) : null}
                  </div>
                  <button
                    type="submit"
                    data-testid="btn-save-settings"
                    disabled={updateSettingsMutation.isPending}
                    className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-zinc-900 px-4 text-[12.5px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:opacity-50"
                  >
                    {updateSettingsMutation.isPending ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Save className="h-3.5 w-3.5" />
                    )}
                    <span>保存设置</span>
                  </button>
                </div>
              </form>
            )}
          </section>

          {/* 2. Saved Rooms Management */}
          <section className="rounded-xl border border-line bg-surface-panel p-5 shadow-sm">
            <div className="flex items-center justify-between border-b border-line pb-3">
              <div className="flex items-center gap-2">
                <Bookmark className="h-4 w-4 text-ink-secondary" />
                <div>
                  <h2 className="text-[14px] font-semibold text-ink">常用直播间管理</h2>
                  <p className="text-[12px] text-ink-muted">
                    连接过的直播间会自动沉淀为常用项，支持修改固定显示名称或归档移除
                  </p>
                </div>
              </div>
              <span className="rounded-md bg-surface-muted px-2 py-0.5 font-mono text-[11.5px] text-ink-secondary">
                {roomsQuery.data?.length ?? 0} 个
              </span>
            </div>

            {roomFeedback ? (
              <div className="mt-3 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">
                {roomFeedback}
              </div>
            ) : null}

            <div className="mt-3 space-y-2">
              {roomsQuery.isLoading ? (
                <div className="flex items-center gap-2 py-6 text-[12.5px] text-ink-muted">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  <span>加载常用直播间…</span>
                </div>
              ) : (roomsQuery.data ?? []).length === 0 ? (
                <div className="rounded-lg border border-dashed border-line py-8 text-center text-[12.5px] text-ink-muted">
                  暂无常用直播间。在录制工作台成功连接直播间后会自动添加到此处。
                </div>
              ) : (
                (roomsQuery.data ?? []).map((room) => {
                  const isEditing = editingRoomId === room.room_id;
                  const isConfirmingDelete = confirmDeleteRoomId === room.room_id;

                  return (
                    <div
                      key={room.room_id}
                      className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line bg-surface-elevated/50 px-3.5 py-2.5"
                    >
                      <div className="min-w-0 flex-1">
                        {isEditing ? (
                          <div className="flex items-center gap-2">
                            <input
                              type="text"
                              value={editingName}
                              onChange={(e) => setEditingName(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                                if (e.key === "Enter") {
                                  e.preventDefault();
                                  if (renameRoomMutation.isPending) return;
                                  renameRoomMutation.mutate({
                                    roomId: room.room_id,
                                    name: editingName.trim(),
                                  });
                                } else if (e.key === "Escape") {
                                  setEditingRoomId(null);
                                }
                              }}
                              autoFocus
                              className="h-8 w-full max-w-xs rounded-md border border-accent bg-white px-2.5 text-[12.5px] text-ink outline-none"
                            />
                            <button
                              type="button"
                              disabled={renameRoomMutation.isPending}
                              onClick={() =>
                                renameRoomMutation.mutate({
                                  roomId: room.room_id,
                                  name: editingName.trim(),
                                })
                              }
                              className="inline-flex h-8 items-center gap-1 rounded-md bg-zinc-900 px-2.5 text-[12px] font-medium text-white hover:bg-zinc-800"
                            >
                              <Check className="h-3.5 w-3.5" />
                              <span>保存</span>
                            </button>
                            <button
                              type="button"
                              onClick={() => setEditingRoomId(null)}
                              className="inline-flex h-8 items-center rounded-md border border-line bg-white px-2 text-[12px] text-ink-secondary hover:text-ink"
                            >
                              <X className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        ) : (
                          <>
                            <div className="flex items-center gap-2">
                              <span className="truncate text-[13px] font-semibold text-ink">
                                {room.name || room.room_id}
                              </span>
                              <span className="rounded bg-surface-muted px-1.5 py-0.5 font-mono text-[10.5px] text-ink-secondary">
                                {room.platform} · {room.room_id}
                              </span>
                            </div>
                            <div className="mt-0.5 flex flex-wrap items-center gap-2 font-mono text-[11px] text-ink-muted">
                              <span className="max-w-[320px] truncate" title={room.room_ref}>
                                {room.room_ref}
                              </span>
                              <span>·</span>
                              <span>最近使用 {formatShanghaiTime(room.last_used_at)}</span>
                            </div>
                          </>
                        )}
                      </div>

                      {!isEditing ? (
                        <div className="flex shrink-0 items-center gap-1.5">
                          {isConfirmingDelete ? (
                            <>
                              <button
                                type="button"
                                disabled={deleteRoomMutation.isPending}
                                onClick={() => deleteRoomMutation.mutate(room.room_id)}
                                className="inline-flex h-7 items-center rounded-md bg-red-600 px-2.5 text-[11.5px] font-medium text-white hover:bg-red-700"
                              >
                                确认移除
                              </button>
                              <button
                                type="button"
                                onClick={() => setConfirmDeleteRoomId(null)}
                                className="inline-flex h-7 items-center rounded-md border border-line bg-white px-2 text-[11.5px] text-ink-secondary hover:text-ink"
                              >
                                取消
                              </button>
                            </>
                          ) : (
                            <>
                              <button
                                type="button"
                                onClick={() => startRenameRoom(room)}
                                className="inline-flex h-7 items-center gap-1 rounded-md border border-line bg-white px-2.5 text-[11.5px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink"
                              >
                                <Pencil className="h-3 w-3" />
                                <span>重命名</span>
                              </button>
                              <button
                                type="button"
                                onClick={() => setConfirmDeleteRoomId(room.room_id)}
                                className="inline-flex h-7 items-center gap-1 rounded-md border border-line bg-white px-2.5 text-[11.5px] font-medium text-ink-secondary transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700"
                              >
                                <Trash2 className="h-3 w-3" />
                                <span>归档</span>
                              </button>
                            </>
                          )}
                        </div>
                      ) : null}
                    </div>
                  );
                })
              )}
            </div>
          </section>

          {/* 3. Host Environment & Setup Wizard */}
          <section
            data-testid="section-env-check"
            className="rounded-xl border border-line bg-surface-panel p-5 shadow-sm"
          >
            <div
              className={cn(
                "flex flex-wrap items-center justify-between gap-3",
                envDetailsExpanded || (selfCheck && !selfCheck.ok) || selfCheckQuery.isError
                  ? "border-b border-line pb-3"
                  : ""
              )}
            >
              <div className="flex flex-wrap items-center gap-2">
                <Cpu className="h-4 w-4 text-ink-secondary" />
                <h2 className="text-[14px] font-semibold text-ink">运行环境与自检</h2>
                {selfCheck ? (
                  <span
                    className={cn(
                      "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium",
                      selfCheck.ok
                        ? "bg-emerald-50 text-emerald-700"
                        : "bg-amber-50 text-amber-800"
                    )}
                  >
                    {selfCheck.ok ? (
                      <CheckCircle2 className="h-3 w-3" />
                    ) : (
                      <AlertTriangle className="h-3 w-3" />
                    )}
                    <span>{selfCheck.ok ? "全部就绪" : "存在待处理项"}</span>
                  </span>
                ) : selfCheckQuery.isLoading ? (
                  <span className="inline-flex items-center gap-1 text-[11.5px] text-ink-muted">
                    <Loader2 className="h-3 w-3 animate-spin" />
                    <span>检测中…</span>
                  </span>
                ) : null}
                {selfCheck && selfCheck.ok && !envDetailsExpanded ? (
                  <span className="text-[12px] text-ink-muted">
                    {browserInstallStatus?.browser_name || "浏览器"} · FFmpeg{" "}
                    {selfCheck.ffmpeg.version || ""} · 可用 {selfCheck.disk_free_gb.toFixed(1)} GB
                  </span>
                ) : null}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {onOpenSetupWizard ? (
                  <button
                    type="button"
                    data-testid="btn-open-setup-wizard"
                    onClick={onOpenSetupWizard}
                    className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg bg-zinc-900 px-3 text-[12px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800"
                  >
                    <Wand2 className="h-3.5 w-3.5" />
                    <span>打开环境向导</span>
                  </button>
                ) : null}
                <button
                  type="button"
                  data-testid="btn-toggle-env-details"
                  onClick={() => setEnvDetailsExpanded((v) => !v)}
                  className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg border border-line bg-surface-elevated px-2.5 text-[12px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:bg-white hover:text-ink"
                >
                  <span>{envDetailsExpanded || (selfCheck && !selfCheck.ok) ? "收起详情" : "详情"}</span>
                  <ChevronDown
                    className={cn(
                      "h-3.5 w-3.5 transition-transform",
                      (envDetailsExpanded || (selfCheck && !selfCheck.ok)) && "rotate-180"
                    )}
                  />
                </button>
              </div>
            </div>

            {selfCheckQuery.isError ? (
              <div className="mt-4 rounded-lg border border-red-200 bg-red-50 p-3 text-[12.5px] text-red-700">
                环境自检失败：{selfCheckQuery.error?.message ?? "无法连接后端接口"}
              </div>
            ) : selfCheck && (envDetailsExpanded || !selfCheck.ok) ? (
              <div className="mt-4 space-y-3">
                <div className="flex justify-end">
                  <button
                    type="button"
                    data-testid="btn-recheck-env"
                    disabled={selfCheckQuery.isFetching}
                    onClick={() => void selfCheckQuery.refetch()}
                    className="inline-flex h-7 items-center gap-1.5 rounded-lg border border-line bg-surface-elevated px-2.5 text-[11.5px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
                  >
                    <RefreshCw
                      className={cn("h-3 w-3", selfCheckQuery.isFetching && "animate-spin")}
                    />
                    <span>重新检测</span>
                  </button>
                </div>
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  <ToolCheckCard
                    title="直播侦察浏览器"
                    subtitle="Chrome / Edge / 内置 Chromium"
                    check={selfCheck.chrome}
                    optionalNote={
                      !selfCheck.chrome.ok && selfCheck.mode === "sim"
                        ? "当前为模拟模式（sim），无需浏览器即可测试"
                        : undefined
                    }
                    footer={
                      !selfCheck.chrome.ok ? (
                        browserInstallStatus?.install_state === "installing" ? (
                          <div
                            data-testid="settings-browser-installing"
                            className="space-y-2 rounded-lg border border-sky-200 bg-sky-50/70 p-2.5"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="truncate text-[11.5px] font-medium text-sky-950">
                                {browserInstallStatus.message || "正在安装内置 Chromium…"}
                              </span>
                              <div className="flex shrink-0 items-center gap-2">
                                <span className="font-mono text-[11.5px] font-semibold tabular-nums text-sky-900">
                                  {browserInstallStatus.percent.toFixed(0)}%
                                </span>
                                <button
                                  type="button"
                                  data-testid="btn-settings-cancel-browser-install"
                                  disabled={cancelBrowserInstallMutation.isPending}
                                  onClick={() => cancelBrowserInstallMutation.mutate()}
                                  className="inline-flex h-6 items-center gap-1 rounded border border-sky-300 bg-white px-2 text-[11px] font-medium text-sky-900 hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:opacity-50"
                                >
                                  <X className="h-3 w-3" />
                                  <span>取消</span>
                                </button>
                              </div>
                            </div>
                            <div className="h-1.5 w-full overflow-hidden rounded-full bg-sky-100">
                              <div
                                className="h-full rounded-full bg-sky-600 transition-[width] duration-300 ease-out"
                                style={{
                                  width: `${Math.min(100, Math.max(0, browserInstallStatus.percent))}%`,
                                }}
                              />
                            </div>
                          </div>
                        ) : (
                          <div className="space-y-2">
                            {browserInstallStatus?.install_state === "failed" ? (
                              <p className="text-[11.5px] text-red-700">
                                {browserInstallStatus.error ||
                                  browserInstallStatus.message ||
                                  "内置 Chromium 安装失败"}
                              </p>
                            ) : null}
                            <button
                              type="button"
                              data-testid="btn-settings-install-browser"
                              disabled={installBrowserMutation.isPending}
                              onClick={() => installBrowserMutation.mutate()}
                              className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-zinc-900 px-3 text-[12px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:opacity-50"
                            >
                              {installBrowserMutation.isPending ? (
                                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                              ) : (
                                <Download className="h-3.5 w-3.5" />
                              )}
                              <span>
                                {browserInstallStatus?.install_state === "failed" ||
                                browserInstallStatus?.install_state === "cancelled"
                                  ? "重新安装内置 Chromium"
                                  : `一键安装内置 Chromium（~${browserInstallStatus?.estimated_size_mb || 160} MB）`}
                              </span>
                            </button>
                          </div>
                        )
                      ) : undefined
                    }
                  />
                  <ToolCheckCard
                    title="FFmpeg"
                    subtitle="要求 ≥ 6.1（支持 hvc1）"
                    check={selfCheck.ffmpeg}
                  />
                  <ToolCheckCard
                    title="ffprobe"
                    subtitle="最高画质与旋转元数据探测"
                    check={selfCheck.ffprobe}
                  />
                  <ToolCheckCard
                    title="Qwen3-ASR 离线字幕"
                    subtitle="本机 MLX 高精度语音转写"
                    check={selfCheck.asr}
                    optionalNote={
                      !selfCheck.asr.ok
                        ? "可选功能：未安装 mlx-audio 或本地模型权重时，不影响核心直播录制与切片"
                        : undefined
                    }
                    optionalBadgeLabel="可选未就绪"
                  />

                  {/* Disk Space Card */}
                  <div className="flex items-start justify-between gap-3 rounded-xl border border-line bg-surface-elevated/60 p-3.5">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <HardDrive className="h-3.5 w-3.5 text-ink-secondary" />
                        <span className="text-[13px] font-semibold text-ink">磁盘剩余空间</span>
                      </div>
                      <p className="mt-1 font-mono text-[12.5px] tabular-nums text-ink-secondary">
                        可用 {selfCheck.disk_free_gb.toFixed(2)} GB（告警阈值{" "}
                        {selfCheck.disk_warn_gb.toFixed(1)} GB）
                      </p>
                      <p
                        className="mt-0.5 truncate font-mono text-[11px] text-ink-muted"
                        title={selfCheck.recordings_dir}
                      >
                        目录：{selfCheck.recordings_dir}
                      </p>
                    </div>
                    <span
                      className={cn(
                        "inline-flex shrink-0 items-center gap-1 rounded-full px-2.5 py-1 text-[11.5px] font-medium",
                        selfCheck.disk_ok
                          ? "bg-emerald-100 text-emerald-800"
                          : "bg-amber-100 text-amber-800"
                      )}
                    >
                      {selfCheck.disk_ok ? (
                        <>
                          <CheckCircle2 className="h-3.5 w-3.5" />
                          <span>充足</span>
                        </>
                      ) : (
                        <>
                          <AlertTriangle className="h-3.5 w-3.5" />
                          <span>低于阈值</span>
                        </>
                      )}
                    </span>
                  </div>
                  {/* Proxy Env Detection Card */}
                  <div className="flex items-start justify-between gap-3 rounded-xl border border-line bg-surface-elevated/60 p-3.5">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <ShieldAlert className="h-3.5 w-3.5 text-ink-secondary" />
                        <span className="text-[13px] font-semibold text-ink">
                          系统代理环境变量检测
                        </span>
                      </div>
                      {selfCheck.proxy_env_detected.length > 0 ? (
                        <>
                          <p className="mt-1 text-[12px] text-ink-secondary">
                            检测到代理环境变量，拉流时自动剥离以直连 CDN：
                          </p>
                          <div className="mt-1.5 flex flex-wrap gap-1.5">
                            {selfCheck.proxy_env_detected.map((name) => (
                              <span
                                key={name}
                                className="rounded border border-amber-200 bg-amber-50 px-2 py-0.5 font-mono text-[11px] text-amber-800"
                              >
                                {name}
                              </span>
                            ))}
                          </div>
                        </>
                      ) : (
                        <p className="mt-1 text-[12px] text-ink-secondary">
                          未检测到代理环境变量，网络直连纯净。
                        </p>
                      )}
                    </div>
                    <span
                      className={cn(
                        "inline-flex shrink-0 items-center gap-1 rounded-full px-2.5 py-1 text-[11.5px] font-medium",
                        selfCheck.proxy_env_detected.length > 0
                          ? "bg-sky-100 text-sky-800"
                          : "bg-emerald-100 text-emerald-800"
                      )}
                    >
                      {selfCheck.proxy_env_detected.length > 0 ? "自动剥离" : "无代理"}
                    </span>
                  </div>
                </div>
              </div>
            ) : null}
          </section>
        </div>
      </div>
    </div>
  );
}
