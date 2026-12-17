import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type KeyboardEvent,
} from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  ArrowUpCircle,
  Captions,
  Check,
  CheckCircle2,
  ChevronDown,
  Download,
  FolderCog,
  FolderOpen,
  FolderSearch,
  HardDrive,
  Loader2,
  RefreshCw,
  RotateCcw,
  Settings as SettingsIcon,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  Upload,
  X,
  XCircle,
} from "lucide-react";

import { ACTIVE_UPDATE_STATES, formatVersionTag } from "@/components/update/UpdateModal";
import { useI18n, type UiLanguageSetting } from "@/i18n";
import { api, ApiError } from "@/lib/api";
import { cn, formatBytes } from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";
import { toast } from "@/store/useToastStore";
import type { Settings, SettingsUpdateRequest, SliceMode } from "@/types/api";

const RETENTION_PRESET_DAYS = [0, 7, 14, 30] as const;

const LANGUAGE_OPTIONS: ReadonlyArray<{ value: UiLanguageSetting; fixedLabel?: string }> = [
  { value: "auto" },
  { value: "zh-CN", fixedLabel: "简体中文" },
  { value: "en-US", fixedLabel: "English" },
];

const ASR_MODEL_TOOLTIP = "Qwen3-ASR-1.7B";
const MAX_ASR_HOTWORDS = 150;
const HOTWORDS_DEBOUNCE_MS = 700;
const SAVED_FLASH_MS = 1800;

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

function stringArraysEqual(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function blurOnEnter(e: KeyboardEvent<HTMLInputElement>) {
  if (e.nativeEvent.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter") {
    e.currentTarget.blur();
  }
}

interface SettingsFormState {
  recordings_dir: string;
  slice_mode: SliceMode;
  min_clip_sec: string;
  auto_export_tail: boolean;
  prebuffer_gop_sec: string;
  disk_warn_gb: string;
  disk_stop_gb: string;
  raw_retention_days: number;
  asr_hotwords_text: string;
  asr_auto_transcribe: boolean;
  auto_download_updates: boolean;
}

type FieldErrorKey =
  | "recordings_dir"
  | "min_clip_sec"
  | "prebuffer_gop_sec"
  | "disk_warn_gb"
  | "disk_stop_gb"
  | "asr_hotwords_text";

type FieldErrors = Partial<Record<FieldErrorKey, string>>;

function ToggleSwitch({
  checked,
  disabled,
  testId,
  onChange,
}: {
  checked: boolean;
  disabled?: boolean;
  testId?: string;
  onChange: (checked: boolean) => void;
}) {
  return (
    <span className="relative inline-flex h-5 w-9 shrink-0 items-center">
      <input
        type="checkbox"
        data-testid={testId}
        disabled={disabled}
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
        className="peer sr-only"
      />
      <span className="h-5 w-9 rounded-full bg-zinc-300 transition-colors peer-checked:bg-zinc-900 peer-focus-visible:ring-2 peer-focus-visible:ring-zinc-900/20 peer-disabled:opacity-50" />
      <span className="pointer-events-none absolute left-0.5 h-4 w-4 rounded-full bg-white shadow-sm transition-transform peer-checked:translate-x-4" />
    </span>
  );
}

function buildFormFromSettings(d: Settings): SettingsFormState {
  return {
    recordings_dir: d.recordings_dir,
    slice_mode: d.slice_mode,
    min_clip_sec: String(d.min_clip_sec),
    auto_export_tail: d.auto_export_tail,
    prebuffer_gop_sec: String(d.prebuffer_gop_sec),
    disk_warn_gb: String(d.disk_warn_gb),
    disk_stop_gb: String(d.disk_stop_gb),
    raw_retention_days: d.raw_retention_days ?? 0,
    asr_hotwords_text: (d.asr_hotwords ?? []).join("\n"),
    asr_auto_transcribe: Boolean(d.asr_auto_transcribe),
    auto_download_updates: d.auto_download_updates ?? true,
  };
}

export function SettingsPage({
  onOpenUpdateModal,
}: {
  onOpenUpdateModal?: () => void;
} = {}) {
  const { t, languageSetting, setLanguageSetting, syncFromServerLanguage } = useI18n();
  const queryClient = useQueryClient();
  const setDiskWarnGb = useRecorderStore((s) => s.setDiskWarnGb);

  const settingsQuery = useQuery({
    queryKey: ["settings"],
    queryFn: () => api.settings.get(),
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

  const updateStatusQuery = useQuery({
    queryKey: ["app-update-status"],
    queryFn: () => api.app.updateStatus(),
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      return state && ACTIVE_UPDATE_STATES.has(state) ? 800 : false;
    },
  });

  const [form, setForm] = useState<SettingsFormState | null>(null);
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
  const [savedFlash, setSavedFlash] = useState(false);
  const [advancedExpanded, setAdvancedExpanded] = useState(false);
  const [confirmUninstallAsr, setConfirmUninstallAsr] = useState(false);

  const hotwordsFileInputRef = useRef<HTMLInputElement | null>(null);
  const focusedFieldRef = useRef<string | null>(null);
  const hasInitializedFormRef = useRef(false);
  const saveSeqRef = useRef(0);
  const savedFlashTimerRef = useRef<number | null>(null);
  const hotwordsDebounceRef = useRef<number | null>(null);
  const savedSettingsRef = useRef<Settings | undefined>(settingsQuery.data);
  savedSettingsRef.current = settingsQuery.data;

  const triggerSavedFlash = useCallback(() => {
    setSavedFlash(true);
    if (savedFlashTimerRef.current !== null) {
      window.clearTimeout(savedFlashTimerRef.current);
    }
    savedFlashTimerRef.current = window.setTimeout(() => {
      setSavedFlash(false);
      savedFlashTimerRef.current = null;
    }, SAVED_FLASH_MS);
  }, []);

  useEffect(() => {
    return () => {
      if (savedFlashTimerRef.current !== null) {
        window.clearTimeout(savedFlashTimerRef.current);
      }
      if (hotwordsDebounceRef.current !== null) {
        window.clearTimeout(hotwordsDebounceRef.current);
      }
    };
  }, []);

  // Sync settingsQuery.data into local form without clobbering active typing
  useEffect(() => {
    if (!settingsQuery.data) return;
    const d = settingsQuery.data;
    if (d.ui_language) {
      syncFromServerLanguage(d.ui_language);
    }
    if (!hasInitializedFormRef.current) {
      hasInitializedFormRef.current = true;
      setForm(buildFormFromSettings(d));
      return;
    }

    const focused = focusedFieldRef.current;
    const hasPendingHotwords = hotwordsDebounceRef.current !== null;

    setForm((prev) => {
      if (!prev) return buildFormFromSettings(d);
      return {
        recordings_dir: focused === "recordings_dir" ? prev.recordings_dir : d.recordings_dir,
        slice_mode: d.slice_mode,
        min_clip_sec: focused === "min_clip_sec" ? prev.min_clip_sec : String(d.min_clip_sec),
        auto_export_tail: d.auto_export_tail,
        prebuffer_gop_sec:
          focused === "prebuffer_gop_sec" ? prev.prebuffer_gop_sec : String(d.prebuffer_gop_sec),
        disk_warn_gb: focused === "disk_warn_gb" ? prev.disk_warn_gb : String(d.disk_warn_gb),
        disk_stop_gb: focused === "disk_stop_gb" ? prev.disk_stop_gb : String(d.disk_stop_gb),
        raw_retention_days: d.raw_retention_days ?? 0,
        asr_hotwords_text:
          focused === "asr_hotwords_text" || hasPendingHotwords
            ? prev.asr_hotwords_text
            : (d.asr_hotwords ?? []).join("\n"),
        asr_auto_transcribe: Boolean(d.asr_auto_transcribe),
        auto_download_updates: d.auto_download_updates ?? true,
      };
    });
  }, [settingsQuery.data, syncFromServerLanguage]);

  const selfCheck = selfCheckQuery.data;

  const clearFieldError = useCallback((...keys: FieldErrorKey[]) => {
    setFieldErrors((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const k of keys) {
        if (next[k] !== undefined) {
          delete next[k];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, []);

  const setFieldError = useCallback((key: FieldErrorKey, message: string) => {
    setFieldErrors((prev) => (prev[key] === message ? prev : { ...prev, [key]: message }));
  }, []);

  const savePatch = useCallback(
    async (
      patch: SettingsUpdateRequest,
      options?: { silent?: boolean; onErrorRevert?: () => void }
    ) => {
      const seq = ++saveSeqRef.current;
      try {
        const updated = await api.settings.update(patch);
        if (seq === saveSeqRef.current) {
          queryClient.setQueryData(["settings"], updated);
        }
        setDiskWarnGb(updated.disk_warn_gb);
        if (
          patch.recordings_dir !== undefined ||
          patch.disk_warn_gb !== undefined ||
          patch.disk_stop_gb !== undefined ||
          patch.asr_models_dir !== undefined
        ) {
          void queryClient.invalidateQueries({ queryKey: ["self-check"] });
          void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
        }
        if (patch.asr_models_dir !== undefined || patch.asr_model_name !== undefined) {
          void queryClient.invalidateQueries({ queryKey: ["asr-models-status"] });
        }
        if (!options?.silent) {
          triggerSavedFlash();
        }
      } catch (err) {
        options?.onErrorRevert?.();
        toast.error(err instanceof ApiError ? err.detail : t("settings.error.saveFailed"));
      }
    },
    [queryClient, setDiskWarnGb, t, triggerSavedFlash]
  );

  // Instant-save field validators / committers
  const commitRecordingsDir = useCallback(
    (rawValue: string) => {
      const trimmed = rawValue.trim();
      if (!trimmed) {
        setFieldError("recordings_dir", t("settings.error.dirEmpty"));
        return;
      }
      clearFieldError("recordings_dir");
      const saved = savedSettingsRef.current;
      if (saved && trimmed === saved.recordings_dir) return;
      void savePatch({ recordings_dir: trimmed });
    },
    [clearFieldError, savePatch, setFieldError, t]
  );

  const commitMinClipSec = useCallback(
    (rawValue: string) => {
      const val = Number(rawValue);
      if (!rawValue.trim() || !Number.isFinite(val) || val < 0.5 || val > 10) {
        setFieldError("min_clip_sec", t("settings.error.minClipRange"));
        return;
      }
      clearFieldError("min_clip_sec");
      const saved = savedSettingsRef.current;
      if (saved && val === saved.min_clip_sec) return;
      void savePatch({ min_clip_sec: val });
    },
    [clearFieldError, savePatch, setFieldError, t]
  );

  const commitPrebufferSec = useCallback(
    (rawValue: string) => {
      const val = Number(rawValue);
      if (!rawValue.trim() || !Number.isFinite(val) || val < 1 || val > 10) {
        setFieldError("prebuffer_gop_sec", t("settings.error.prebufferRange"));
        return;
      }
      clearFieldError("prebuffer_gop_sec");
      const saved = savedSettingsRef.current;
      if (saved && val === saved.prebuffer_gop_sec) return;
      void savePatch({ prebuffer_gop_sec: val });
    },
    [clearFieldError, savePatch, setFieldError, t]
  );

  const commitDiskThresholds = useCallback(
    (rawWarn: string, rawStop: string, editedField: "disk_warn_gb" | "disk_stop_gb") => {
      const warnGb = Number(rawWarn);
      const stopGb = Number(rawStop);
      let hasError = false;

      if (!rawWarn.trim() || !Number.isFinite(warnGb) || warnGb < 0.5) {
        setFieldError("disk_warn_gb", t("settings.error.diskWarnMin"));
        hasError = true;
      } else {
        clearFieldError("disk_warn_gb");
      }

      if (!rawStop.trim() || !Number.isFinite(stopGb) || stopGb < 0.2) {
        setFieldError("disk_stop_gb", t("settings.error.diskStopMin"));
        hasError = true;
      } else {
        clearFieldError("disk_stop_gb");
      }

      if (hasError) return;

      if (stopGb >= warnGb) {
        if (editedField === "disk_warn_gb") {
          setFieldError("disk_warn_gb", t("settings.error.diskWarnGtStop"));
        } else {
          setFieldError("disk_stop_gb", t("settings.error.diskStopLtWarn"));
        }
        return;
      }

      clearFieldError("disk_warn_gb", "disk_stop_gb");
      const saved = savedSettingsRef.current;
      if (saved && warnGb === saved.disk_warn_gb && stopGb === saved.disk_stop_gb) {
        return;
      }
      void savePatch({ disk_warn_gb: warnGb, disk_stop_gb: stopGb });
    },
    [clearFieldError, savePatch, setFieldError, t]
  );

  const commitHotwords = useCallback(
    (rawText: string) => {
      const parsed = parseHotwordsInput(rawText);
      if (parsed.length > MAX_ASR_HOTWORDS) {
        setFieldError(
          "asr_hotwords_text",
          t("settings.error.hotwordsLimit", { max: MAX_ASR_HOTWORDS, count: parsed.length })
        );
        return;
      }
      clearFieldError("asr_hotwords_text");
      const savedWords = savedSettingsRef.current?.asr_hotwords ?? [];
      if (stringArraysEqual(parsed, savedWords)) return;
      void savePatch({ asr_hotwords: parsed });
    },
    [clearFieldError, savePatch, setFieldError, t]
  );

  const handleHotwordsChange = (nextText: string) => {
    setForm((prev) => (prev ? { ...prev, asr_hotwords_text: nextText } : prev));
    if (hotwordsDebounceRef.current !== null) {
      window.clearTimeout(hotwordsDebounceRef.current);
      hotwordsDebounceRef.current = null;
    }

    const parsed = parseHotwordsInput(nextText);
    if (parsed.length > MAX_ASR_HOTWORDS) {
      setFieldError(
        "asr_hotwords_text",
        t("settings.error.hotwordsLimit", { max: MAX_ASR_HOTWORDS, count: parsed.length })
      );
      return;
    }
    clearFieldError("asr_hotwords_text");

    hotwordsDebounceRef.current = window.setTimeout(() => {
      hotwordsDebounceRef.current = null;
      commitHotwords(nextText);
    }, HOTWORDS_DEBOUNCE_MS);
  };

  const pickDirectoryMutation = useMutation({
    mutationFn: () => api.settings.pickDirectory(),
    onSuccess: (res) => {
      if (res.cancelled || !res.path) return;
      setForm((prev) => (prev ? { ...prev, recordings_dir: res.path! } : prev));
      clearFieldError("recordings_dir");
      void savePatch({ recordings_dir: res.path });
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("settings.error.pickDirFailed"));
    },
  });

  const pickAsrModelsDirMutation = useMutation({
    mutationFn: (defaultPath: string) =>
      api.settings.pickDirectory({
        prompt: t("settings.pickAsrDirPrompt"),
        default_path: defaultPath || undefined,
      }),
    onSuccess: (res) => {
      if (res.cancelled || !res.path) return;
      setConfirmUninstallAsr(false);
      void savePatch({ asr_models_dir: res.path });
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("settings.error.pickDirFailed"));
    },
  });

  const openAsrModelsDirMutation = useMutation({
    mutationFn: () => api.settings.openAsrModelsDir(),
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("settings.error.openAsrDirFailed"));
    },
  });

  const openRecordingsDirMutation = useMutation({
    mutationFn: () => api.settings.openRecordingsDir(),
    onError: (err) => {
      toast.error(
        err instanceof ApiError ? err.detail : t("settings.error.openRecordingsDirFailed")
      );
    },
  });

  const openStorageSettingsMutation = useMutation({
    mutationFn: () => api.settings.openStorageSettings(),
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("common.error.openStorageSettings"));
    },
  });

  const startAsrDownloadMutation = useMutation({
    mutationFn: () => api.settings.downloadAsrModels({ use_mirror: true }),
    onSuccess: (status) => {
      queryClient.setQueryData(["asr-models-status"], status);
      if (status.download_state === "ready") {
        void queryClient.invalidateQueries({ queryKey: ["self-check"] });
        toast.success(t("settings.toast.asrReady"));
      }
    },
    onError: (err) => {
      toast.error(
        err instanceof ApiError ? err.detail : t("settings.error.startAsrDownloadFailed")
      );
    },
  });

  const cancelAsrDownloadMutation = useMutation({
    mutationFn: () => api.settings.cancelAsrModelsDownload(),
    onSuccess: (status) => {
      queryClient.setQueryData(["asr-models-status"], status);
      toast.info(t("settings.toast.asrDownloadCancelled"));
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("update.toast.cancelFailed"));
    },
  });

  const uninstallAsrModelsMutation = useMutation({
    mutationFn: () => api.settings.uninstallAsrModels(),
    onSuccess: (status) => {
      setConfirmUninstallAsr(false);
      queryClient.setQueryData(["asr-models-status"], status);
      void queryClient.invalidateQueries({ queryKey: ["settings"] });
      void queryClient.invalidateQueries({ queryKey: ["self-check"] });
      void queryClient.invalidateQueries({ queryKey: ["setup-status"] });
      toast.success(t("settings.toast.asrUninstalled"));
    },
    onError: (err) => {
      toast.error(err instanceof ApiError ? err.detail : t("settings.error.uninstallAsrFailed"));
    },
  });

  const handleImportHotwordsFile = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file || !form) return;

    try {
      const content = await file.text();
      const importedWords = parseHotwordsInput(content);
      if (importedWords.length === 0) {
        toast.info(t("settings.toast.hotwordsEmptyFile"));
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

      if (hotwordsDebounceRef.current !== null) {
        window.clearTimeout(hotwordsDebounceRef.current);
        hotwordsDebounceRef.current = null;
      }

      setForm((prev) => (prev ? { ...prev, asr_hotwords_text: finalWords.join("\n") } : prev));
      clearFieldError("asr_hotwords_text");

      if (addedCount === 0 && !truncated) {
        toast.info(t("settings.toast.hotwordsAllExist"));
        return;
      }

      void savePatch({ asr_hotwords: finalWords });

      if (truncated) {
        toast.warning(
          t("settings.toast.hotwordsImportedTruncated", {
            added: addedCount,
            max: MAX_ASR_HOTWORDS,
          })
        );
      } else {
        toast.success(t("settings.toast.hotwordsImported", { added: addedCount }));
      }
    } catch {
      toast.error(t("settings.error.hotwordsReadFailed"));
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
    toast.success(t("settings.toast.hotwordsExported", { count: words.length }));
  };

  const handleClearHotwords = () => {
    if (!form) return;
    if (hotwordsDebounceRef.current !== null) {
      window.clearTimeout(hotwordsDebounceRef.current);
      hotwordsDebounceRef.current = null;
    }
    setForm((prev) => (prev ? { ...prev, asr_hotwords_text: "" } : prev));
    clearFieldError("asr_hotwords_text");
    void savePatch({ asr_hotwords: [] });
  };

  const asrModelStatus = asrModelStatusQuery.data;
  const updateInstallStatus = updateStatusQuery.data;
  const latestUpdateCheck = updateInstallStatus?.latest_check ?? null;
  const autoDownloadUpdates =
    form?.auto_download_updates ?? settingsQuery.data?.auto_download_updates ?? true;
  const updateInstallState = updateInstallStatus?.state ?? "idle";
  const isSelfUpdateActive = ACTIVE_UPDATE_STATES.has(updateInstallState);
  const isSelfUpdateReadyToRestart = updateInstallState === "ready_to_restart";
  const hasNewVersion = Boolean(
    latestUpdateCheck?.has_update || isSelfUpdateActive || isSelfUpdateReadyToRestart
  );
  const isUpToDate = Boolean(
    !hasNewVersion &&
      latestUpdateCheck &&
      !latestUpdateCheck.has_update &&
      !latestUpdateCheck.error &&
      latestUpdateCheck.configured &&
      latestUpdateCheck.latest_version
  );

  const currentVersionTag = formatVersionTag(latestUpdateCheck?.current_version);
  const latestVersionTag =
    updateInstallStatus?.target_version || latestUpdateCheck?.latest_version
      ? formatVersionTag(updateInstallStatus?.target_version ?? latestUpdateCheck?.latest_version)
      : null;
  const defaultRecordingsDir = settingsQuery.data?.default_recordings_dir ?? "";
  const defaultAsrModelsDir = settingsQuery.data?.default_asr_models_dir ?? "";
  const currentAsrModelsDir =
    asrModelStatus?.models_dir || settingsQuery.data?.asr_models_dir || defaultAsrModelsDir;
  const isCustomAsrModelsDir = Boolean(
    defaultAsrModelsDir && currentAsrModelsDir && currentAsrModelsDir !== defaultAsrModelsDir
  );
  const canResetDefaultDir = Boolean(
    form && defaultRecordingsDir && form.recordings_dir.trim() !== defaultRecordingsDir
  );
  const parsedHotwordsCount = form ? parseHotwordsInput(form.asr_hotwords_text).length : 0;

  const isModelDownloading = asrModelStatus?.download_state === "downloading";
  const isAllModelWeightsReady = Boolean(asrModelStatus?.qwen_ready && asrModelStatus?.vad_ready);
  const hasInstalledAsrArtifacts = Boolean(asrModelStatus?.qwen_ready || asrModelStatus?.vad_ready);
  const isModelFullyReady = Boolean(isAllModelWeightsReady && asrModelStatus?.mlx_installed);
  const isModelFailed = asrModelStatus?.download_state === "failed";
  const isModelCancelled = asrModelStatus?.download_state === "cancelled";

  useEffect(() => {
    if (isModelDownloading || !hasInstalledAsrArtifacts) {
      setConfirmUninstallAsr(false);
    }
  }, [isModelDownloading, hasInstalledAsrArtifacts]);

  const showSimBadge = selfCheck?.mode === "sim";

  return (
    <div className="flex h-full min-h-0 flex-col bg-surface-app">
      {/* Header */}
      <header className="flex h-[52px] shrink-0 items-center justify-between border-b border-line bg-surface-panel px-5">
        <div className="flex items-center gap-2.5">
          <SettingsIcon className="h-4 w-4 text-ink-secondary" />
          <h1 className="text-[14.5px] font-semibold text-ink">{t("settings.title")}</h1>
        </div>

        <div className="flex items-center gap-2">
          {savedFlash ? (
            <span
              data-testid="indicator-settings-saved"
              className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2.5 py-0.5 text-[11.5px] font-medium text-emerald-700 transition-opacity"
            >
              <Check className="h-3 w-3" />
              <span>{t("settings.saved")}</span>
            </span>
          ) : null}

          {showSimBadge ? (
            <span className="inline-flex items-center rounded-full bg-surface-muted px-2.5 py-0.5 text-[11.5px] font-medium text-ink-secondary">
              {t("settings.simMode")}
            </span>
          ) : null}
        </div>
      </header>

      {/* Main Scroll Area */}
      <div className="min-h-0 flex-1 overflow-y-auto p-5">
        <div className="mx-auto max-w-4xl space-y-5">
          {/* Section 1: 录制 / Recording */}
          <section
            data-testid="section-recording"
            className="rounded-xl border border-line bg-surface-panel p-5 shadow-sm"
          >
            <div className="flex items-center gap-2 border-b border-line pb-3">
              <FolderCog className="h-4 w-4 text-ink-secondary" />
              <h2 className="text-[14px] font-semibold text-ink">
                {t("settings.section.recording")}
              </h2>
            </div>

            {settingsQuery.isLoading || !form ? (
              <div className="flex items-center gap-2 py-8 text-[12.5px] text-ink-muted">
                <Loader2 className="h-4 w-4 animate-spin" />
                <span>{t("settings.loading")}</span>
              </div>
            ) : (
              <div className="mt-4 space-y-5">
                {/* 录像保存位置 */}
                <div>
                  <label
                    htmlFor="recordings-dir"
                    className="block text-[12.5px] font-medium text-ink"
                  >
                    {t("settings.recording.dirLabel")}
                  </label>
                  <div className="mt-1.5 flex flex-wrap items-center gap-2">
                    <input
                      id="recordings-dir"
                      data-testid="input-recordings-dir"
                      type="text"
                      value={form.recordings_dir}
                      onFocus={() => {
                        focusedFieldRef.current = "recordings_dir";
                      }}
                      onChange={(e) => {
                        setForm({ ...form, recordings_dir: e.target.value });
                        if (fieldErrors.recordings_dir && e.target.value.trim()) {
                          clearFieldError("recordings_dir");
                        }
                      }}
                      onBlur={(e) => {
                        if (focusedFieldRef.current === "recordings_dir") {
                          focusedFieldRef.current = null;
                        }
                        commitRecordingsDir(e.target.value);
                      }}
                      onKeyDown={blurOnEnter}
                      className={cn(
                        "h-9 min-w-[240px] flex-1 rounded-lg border bg-surface-elevated px-3 font-mono text-[12.5px] text-ink outline-none focus:border-accent focus:bg-white",
                        fieldErrors.recordings_dir ? "border-red-400" : "border-line"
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
                      <span>{t("common.chooseFolder")}</span>
                    </button>
                    <button
                      type="button"
                      data-testid="btn-open-recordings-dir"
                      disabled={openRecordingsDirMutation.isPending}
                      onClick={() => openRecordingsDirMutation.mutate()}
                      className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border border-line bg-surface-elevated px-3 text-[12px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:bg-white hover:text-ink disabled:opacity-50"
                    >
                      {openRecordingsDirMutation.isPending ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <FolderOpen className="h-3.5 w-3.5" />
                      )}
                      <span>{t("common.openFolder")}</span>
                    </button>
                    {canResetDefaultDir ? (
                      <button
                        type="button"
                        data-testid="btn-reset-default-dir"
                        onClick={() => {
                          if (!defaultRecordingsDir) return;
                          setForm({ ...form, recordings_dir: defaultRecordingsDir });
                          clearFieldError("recordings_dir");
                          void savePatch({ recordings_dir: defaultRecordingsDir });
                        }}
                        title={t("settings.recording.resetDirTitle", { path: defaultRecordingsDir })}
                        className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border border-line bg-surface-elevated px-3 text-[12px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:bg-white hover:text-ink"
                      >
                        <RotateCcw className="h-3.5 w-3.5" />
                        <span>{t("common.resetDefault")}</span>
                      </button>
                    ) : null}
                  </div>
                  {fieldErrors.recordings_dir ? (
                    <p className="mt-1 text-[11.5px] font-medium text-red-600">
                      {fieldErrors.recordings_dir}
                    </p>
                  ) : (
                    <p className="mt-1 text-[11.5px] text-ink-muted">
                      {t("settings.recording.dirHint")}
                    </p>
                  )}
                </div>

                {/* 默认切片方式 */}
                <div>
                  <span className="block text-[12.5px] font-medium text-ink">
                    {t("settings.recording.sliceModeLabel")}
                  </span>
                  <div className="mt-1.5 grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                    {(
                      [
                        {
                          value: "copy",
                          title: t("clip.mode.fast"),
                          desc: t("settings.recording.modeFastDesc"),
                        },
                        {
                          value: "smart_cut",
                          title: t("clip.mode.precise"),
                          desc: t("settings.recording.modePreciseDesc"),
                        },
                      ] as const
                    ).map((opt) => {
                      const active = form.slice_mode === opt.value;
                      return (
                        <button
                          key={opt.value}
                          type="button"
                          data-testid={`btn-slice-mode-${opt.value}`}
                          onClick={() => {
                            if (form.slice_mode === opt.value) return;
                            const previousMode = form.slice_mode;
                            setForm({ ...form, slice_mode: opt.value });
                            void savePatch(
                              { slice_mode: opt.value },
                              {
                                onErrorRevert: () =>
                                  setForm((prev) =>
                                    prev ? { ...prev, slice_mode: previousMode } : prev
                                  ),
                              }
                            );
                          }}
                          className={cn(
                            "rounded-xl border p-3 text-left transition-colors",
                            active
                              ? "border-zinc-900 bg-zinc-900 text-white"
                              : "border-line bg-surface-elevated hover:border-line-strong"
                          )}
                        >
                          <div className="flex items-center gap-1.5 text-[13px] font-semibold">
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

                {/* 停止录制时自动保存最后一段 */}
                <label className="flex cursor-pointer items-center justify-between gap-3 rounded-xl border border-line bg-surface-elevated/60 px-3.5 py-2.5">
                  <div>
                    <div className="text-[12.5px] font-medium text-ink">
                      {t("settings.recording.autoExportTail")}
                    </div>
                    <div className="text-[11.5px] text-ink-muted">
                      {t("settings.recording.autoExportTailDesc")}
                    </div>
                  </div>
                  <ToggleSwitch
                    testId="toggle-auto-export-tail"
                    checked={form.auto_export_tail}
                    onChange={(next) => {
                      const prevVal = form.auto_export_tail;
                      setForm({ ...form, auto_export_tail: next });
                      void savePatch(
                        { auto_export_tail: next },
                        {
                          onErrorRevert: () =>
                            setForm((prev) =>
                              prev ? { ...prev, auto_export_tail: prevVal } : prev
                            ),
                        }
                      );
                    }}
                  />
                </label>

                {/* 自动释放空间 + 磁盘剩余空间提醒 */}
                <div>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[12.5px] font-medium text-ink">
                      {t("settings.recording.autoCleanup")}
                    </span>
                    {selfCheck ? (
                      <span
                        data-testid="badge-disk-space"
                        className={cn(
                          "inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-mono text-[11.5px] font-medium tabular-nums",
                          selfCheck.disk_ok
                            ? "bg-surface-muted text-ink-secondary"
                            : "bg-amber-100 text-amber-800"
                        )}
                      >
                        {selfCheck.disk_ok ? (
                          <HardDrive className="h-3 w-3 text-ink-muted" />
                        ) : (
                          <AlertTriangle className="h-3 w-3" />
                        )}
                        <span>
                          {t("common.diskFree", { gb: selfCheck.disk_free_gb.toFixed(1) })}
                          {selfCheck.disk_ok ? "" : t("settings.recording.diskLowSuffix")}
                        </span>
                      </span>
                    ) : null}
                  </div>
                  <div className="mt-2 flex flex-wrap items-center gap-1.5">
                    {RETENTION_PRESET_DAYS.map((days) => {
                      const active = form.raw_retention_days === days;
                      const label =
                        days === 0
                          ? t("settings.recording.retentionNever")
                          : t("settings.recording.retentionDays", { days });
                      return (
                        <button
                          key={days}
                          type="button"
                          data-testid={`btn-retention-${days}`}
                          onClick={() => {
                            if (form.raw_retention_days === days) return;
                            const prevDays = form.raw_retention_days;
                            setForm({ ...form, raw_retention_days: days });
                            void savePatch(
                              { raw_retention_days: days },
                              {
                                onErrorRevert: () =>
                                  setForm((prev) =>
                                    prev ? { ...prev, raw_retention_days: prevDays } : prev
                                  ),
                              }
                            );
                          }}
                          className={cn(
                            "h-8 rounded-full border px-3.5 text-[12px] font-medium transition-colors",
                            active
                              ? "border-zinc-900 bg-zinc-900 text-white"
                              : "border-line bg-white text-ink-secondary hover:border-line-strong hover:text-ink"
                          )}
                        >
                          {label}
                        </button>
                      );
                    })}
                  </div>
                  <p className="mt-1.5 text-[11.5px] text-ink-muted">
                    {t("settings.recording.autoCleanupDesc")}
                  </p>

                  {selfCheck && !selfCheck.disk_ok ? (
                    <div
                      data-testid="card-disk-low-warning"
                      className="mt-2.5 flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-amber-200 bg-amber-50/75 px-3.5 py-2.5"
                    >
                      <div className="flex min-w-0 items-center gap-2 text-[12px] text-amber-900">
                        <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600" />
                        <span className="min-w-0">
                          {t("settings.recording.diskLowPrefix")}{" "}
                          <span className="font-mono font-semibold tabular-nums">
                            {selfCheck.disk_free_gb.toFixed(1)} GB
                          </span>
                          {t("settings.recording.diskLowSuffixDetail", {
                            warn: selfCheck.disk_warn_gb.toFixed(1),
                          })}
                        </span>
                      </div>
                      <button
                        type="button"
                        data-testid="btn-open-storage-settings"
                        disabled={openStorageSettingsMutation.isPending}
                        onClick={() => openStorageSettingsMutation.mutate()}
                        className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg border border-amber-300 bg-white px-3 text-[12px] font-medium text-amber-900 transition-colors hover:bg-amber-100/70 disabled:opacity-50"
                      >
                        {openStorageSettingsMutation.isPending ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <HardDrive className="h-3.5 w-3.5" />
                        )}
                        <span>{t("common.cleanUpStorage")}</span>
                      </button>
                    </div>
                  ) : null}
                </div>
              </div>
            )}
          </section>

          {/* Section 2: 自动字幕 / Auto Subtitles */}
          <section
            data-testid="section-asr-settings"
            className="rounded-xl border border-line bg-surface-panel p-5 shadow-sm"
          >
            <div className="flex items-center gap-2 border-b border-line pb-3">
              <Captions className="h-4 w-4 text-ink-secondary" />
              <h2 className="text-[14px] font-semibold text-ink">
                {t("settings.section.subtitles")}
              </h2>
            </div>

            {settingsQuery.isLoading || !form ? (
              <div className="flex items-center gap-2 py-8 text-[12.5px] text-ink-muted">
                <Loader2 className="h-4 w-4 animate-spin" />
                <span>{t("settings.asr.loading")}</span>
              </div>
            ) : (
              <div className="mt-4 space-y-4">
                {/* Single compact ASR component status row */}
                <div data-testid="panel-asr-models">
                  {asrModelStatusQuery.isLoading && !asrModelStatus ? (
                    <div className="flex items-center gap-2 rounded-xl border border-line bg-surface-elevated/60 px-3.5 py-2.5 text-[12px] text-ink-muted">
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      <span>{t("settings.asr.checking")}</span>
                    </div>
                  ) : asrModelStatusQuery.isError && !asrModelStatus ? (
                    <div className="flex items-center justify-between gap-2 rounded-xl border border-red-200 bg-red-50 px-3.5 py-2.5 text-[12px] text-red-700">
                      <span>{t("settings.asr.checkFailed")}</span>
                      <button
                        type="button"
                        onClick={() => void asrModelStatusQuery.refetch()}
                        className="inline-flex h-7 items-center gap-1 rounded-md border border-red-200 bg-white px-2.5 text-[11.5px] font-medium text-red-700 hover:bg-red-50"
                      >
                        <RefreshCw className="h-3 w-3" />
                        <span>{t("common.retry")}</span>
                      </button>
                    </div>
                  ) : asrModelStatus ? (
                    isModelFullyReady ? (
                      <div
                        data-testid="card-asr-models-ready"
                        className="space-y-2 rounded-xl border border-emerald-200 bg-emerald-50/75 px-3.5 py-3"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2.5">
                          <div className="flex items-center gap-2" title={ASR_MODEL_TOOLTIP}>
                            <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
                            <span className="text-[12.5px] font-medium text-emerald-900">
                              {t("settings.asr.ready")}
                            </span>
                          </div>
                          <div className="flex flex-wrap items-center gap-1.5">
                            {confirmUninstallAsr ? (
                              <>
                                <button
                                  type="button"
                                  data-testid="btn-confirm-uninstall-asr"
                                  disabled={uninstallAsrModelsMutation.isPending}
                                  onClick={() => uninstallAsrModelsMutation.mutate()}
                                  className="inline-flex h-7 items-center gap-1 rounded-md bg-red-600 px-2.5 text-[11.5px] font-medium text-white transition-colors hover:bg-red-700 disabled:opacity-50"
                                >
                                  {uninstallAsrModelsMutation.isPending ? (
                                    <Loader2 className="h-3 w-3 animate-spin" />
                                  ) : (
                                    <Trash2 className="h-3 w-3" />
                                  )}
                                  <span>{t("settings.asr.confirmUninstall")}</span>
                                </button>
                                <button
                                  type="button"
                                  data-testid="btn-cancel-uninstall-asr"
                                  disabled={uninstallAsrModelsMutation.isPending}
                                  onClick={() => setConfirmUninstallAsr(false)}
                                  className="inline-flex h-7 items-center rounded-md border border-emerald-200 bg-white px-2.5 text-[11.5px] font-medium text-ink-secondary hover:text-ink disabled:opacity-50"
                                >
                                  {t("common.cancel")}
                                </button>
                              </>
                            ) : (
                              <>
                                <button
                                  type="button"
                                  data-testid="btn-asr-open-dir"
                                  disabled={openAsrModelsDirMutation.isPending}
                                  onClick={() => openAsrModelsDirMutation.mutate()}
                                  className="inline-flex h-7 items-center gap-1 rounded-md border border-emerald-200 bg-white px-2.5 text-[11.5px] font-medium text-emerald-900 transition-colors hover:bg-emerald-50 disabled:opacity-50"
                                >
                                  {openAsrModelsDirMutation.isPending ? (
                                    <Loader2 className="h-3 w-3 animate-spin" />
                                  ) : (
                                    <FolderOpen className="h-3 w-3" />
                                  )}
                                  <span>{t("settings.asr.openDir")}</span>
                                </button>
                                <button
                                  type="button"
                                  data-testid="btn-asr-change-dir"
                                  disabled={pickAsrModelsDirMutation.isPending}
                                  onClick={() =>
                                    pickAsrModelsDirMutation.mutate(currentAsrModelsDir)
                                  }
                                  className="inline-flex h-7 items-center gap-1 rounded-md border border-emerald-200 bg-white px-2.5 text-[11.5px] font-medium text-emerald-900 transition-colors hover:bg-emerald-50 disabled:opacity-50"
                                >
                                  {pickAsrModelsDirMutation.isPending ? (
                                    <Loader2 className="h-3 w-3 animate-spin" />
                                  ) : (
                                    <FolderSearch className="h-3 w-3" />
                                  )}
                                  <span>{t("settings.asr.changeDir")}</span>
                                </button>
                                <button
                                  type="button"
                                  data-testid="btn-uninstall-asr"
                                  onClick={() => setConfirmUninstallAsr(true)}
                                  className="inline-flex h-7 items-center gap-1 rounded-md border border-emerald-200 bg-white px-2.5 text-[11.5px] font-medium text-ink-secondary transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700"
                                >
                                  <Trash2 className="h-3 w-3" />
                                  <span>{t("settings.asr.uninstall")}</span>
                                </button>
                              </>
                            )}
                          </div>
                        </div>
                        {currentAsrModelsDir ? (
                          <div className="flex items-center justify-between gap-2 text-[11px] text-emerald-900/75">
                            <span
                              className="min-w-0 truncate font-mono"
                              title={currentAsrModelsDir}
                            >
                              {t("settings.asr.location", { dir: currentAsrModelsDir })}
                            </span>
                            {isCustomAsrModelsDir ? (
                              <button
                                type="button"
                                data-testid="btn-reset-default-asr-dir"
                                onClick={() => {
                                  setConfirmUninstallAsr(false);
                                  void savePatch({ asr_models_dir: defaultAsrModelsDir });
                                }}
                                title={t("settings.asr.resetDirTitle", {
                                  dir: defaultAsrModelsDir,
                                })}
                                className="shrink-0 font-medium text-emerald-800 hover:underline"
                              >
                                {t("common.resetDefault")}
                              </button>
                            ) : null}
                          </div>
                        ) : null}
                      </div>
                    ) : isModelDownloading ? (
                      <div
                        data-testid="card-asr-models-downloading"
                        className="relative overflow-hidden rounded-xl border border-sky-200 bg-sky-50/60 px-3.5 py-3"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex min-w-0 items-center gap-2">
                            <Loader2 className="h-4 w-4 shrink-0 animate-spin text-sky-600" />
                            <span
                              className="truncate text-[12.5px] font-medium text-sky-950"
                              title={ASR_MODEL_TOOLTIP}
                            >
                              {asrModelStatus.message || t("settings.asr.installingFallback")}
                            </span>
                          </div>
                          <div className="flex shrink-0 items-center gap-2.5">
                            <span
                              data-testid="asr-download-percent"
                              className="font-mono text-[12px] font-semibold tabular-nums text-sky-900"
                            >
                              {asrModelStatus.percent.toFixed(1)}%
                              {asrModelStatus.total_bytes > 0
                                ? ` · ${formatBytes(asrModelStatus.downloaded_bytes)} / ${formatBytes(asrModelStatus.total_bytes)}`
                                : ""}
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
                              <span>{t("common.cancel")}</span>
                            </button>
                          </div>
                        </div>
                        {currentAsrModelsDir ? (
                          <p
                            className="mt-1.5 truncate font-mono text-[11px] text-sky-900/75"
                            title={currentAsrModelsDir}
                          >
                            {t("settings.asr.installLocation", { dir: currentAsrModelsDir })}
                          </p>
                        ) : null}
                        <div
                          data-testid="asr-download-progress-bar"
                          className="pointer-events-none absolute inset-x-0 bottom-0 h-1 bg-sky-100"
                        >
                          <div
                            className="h-full bg-sky-500 transition-[width] duration-300 ease-out"
                            style={{
                              width: `${Math.min(100, Math.max(0, asrModelStatus.percent))}%`,
                            }}
                          />
                        </div>
                      </div>
                    ) : (
                      <div
                        data-testid="card-asr-models-missing"
                        className="space-y-2 rounded-xl border border-line bg-surface-elevated/60 px-3.5 py-3"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2.5">
                          <div className="flex items-center gap-2" title={ASR_MODEL_TOOLTIP}>
                            <Download className="h-4 w-4 shrink-0 text-ink-secondary" />
                            <span className="text-[12.5px] font-medium text-ink">
                              {!isAllModelWeightsReady
                                ? t("settings.asr.notInstalled", {
                                    gb: asrModelStatus.estimated_size_gb.toFixed(1),
                                  })
                                : t("settings.asr.unavailable")}
                            </span>
                          </div>

                          <div className="flex flex-wrap items-center gap-1.5">
                            {confirmUninstallAsr && hasInstalledAsrArtifacts ? (
                              <>
                                <button
                                  type="button"
                                  data-testid="btn-confirm-uninstall-asr"
                                  disabled={uninstallAsrModelsMutation.isPending}
                                  onClick={() => uninstallAsrModelsMutation.mutate()}
                                  className="inline-flex h-8 items-center gap-1 rounded-lg bg-red-600 px-3 text-[12px] font-medium text-white transition-colors hover:bg-red-700 disabled:opacity-50"
                                >
                                  {uninstallAsrModelsMutation.isPending ? (
                                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                  ) : (
                                    <Trash2 className="h-3.5 w-3.5" />
                                  )}
                                  <span>{t("settings.asr.confirmUninstall")}</span>
                                </button>
                                <button
                                  type="button"
                                  data-testid="btn-cancel-uninstall-asr"
                                  disabled={uninstallAsrModelsMutation.isPending}
                                  onClick={() => setConfirmUninstallAsr(false)}
                                  className="inline-flex h-8 items-center rounded-lg border border-line bg-white px-2.5 text-[12px] font-medium text-ink-secondary hover:text-ink disabled:opacity-50"
                                >
                                  {t("common.cancel")}
                                </button>
                              </>
                            ) : (
                              <>
                                <button
                                  type="button"
                                  data-testid="btn-asr-change-dir"
                                  disabled={pickAsrModelsDirMutation.isPending}
                                  onClick={() =>
                                    pickAsrModelsDirMutation.mutate(currentAsrModelsDir)
                                  }
                                  className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg border border-line bg-white px-2.5 text-[12px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
                                >
                                  {pickAsrModelsDirMutation.isPending ? (
                                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                  ) : (
                                    <FolderSearch className="h-3.5 w-3.5" />
                                  )}
                                  <span>{t("settings.asr.changeDir")}</span>
                                </button>
                                {hasInstalledAsrArtifacts ? (
                                  <button
                                    type="button"
                                    data-testid="btn-uninstall-asr"
                                    onClick={() => setConfirmUninstallAsr(true)}
                                    className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg border border-line bg-white px-2.5 text-[12px] font-medium text-ink-secondary transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700"
                                  >
                                    <Trash2 className="h-3.5 w-3.5" />
                                    <span>{t("settings.asr.uninstall")}</span>
                                  </button>
                                ) : null}
                                {!isAllModelWeightsReady ? (
                                  <button
                                    type="button"
                                    data-testid="btn-download-asr-models"
                                    disabled={startAsrDownloadMutation.isPending}
                                    onClick={() => startAsrDownloadMutation.mutate()}
                                    className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg bg-zinc-900 px-3.5 text-[12px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800 disabled:cursor-not-allowed disabled:opacity-50"
                                  >
                                    {startAsrDownloadMutation.isPending ? (
                                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                    ) : (
                                      <Download className="h-3.5 w-3.5" />
                                    )}
                                    <span>
                                      {isModelFailed || isModelCancelled
                                        ? t("settings.asr.resumeInstall")
                                        : t("settings.asr.install")}
                                    </span>
                                  </button>
                                ) : null}
                              </>
                            )}
                          </div>
                        </div>

                        {currentAsrModelsDir ? (
                          <div className="flex items-center justify-between gap-2 text-[11px] text-ink-muted">
                            <span
                              className="min-w-0 truncate font-mono"
                              title={currentAsrModelsDir}
                            >
                              {t("settings.asr.installLocation", { dir: currentAsrModelsDir })}
                            </span>
                            {isCustomAsrModelsDir ? (
                              <button
                                type="button"
                                data-testid="btn-reset-default-asr-dir"
                                onClick={() => {
                                  setConfirmUninstallAsr(false);
                                  void savePatch({ asr_models_dir: defaultAsrModelsDir });
                                }}
                                title={t("settings.asr.resetDirTitle", {
                                  dir: defaultAsrModelsDir,
                                })}
                                className="shrink-0 font-medium text-ink-secondary hover:text-ink hover:underline"
                              >
                                {t("common.resetDefault")}
                              </button>
                            ) : null}
                          </div>
                        ) : null}

                        {isModelFailed ? (
                          <div
                            data-testid="asr-download-error"
                            className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[11.5px] text-red-700"
                          >
                            <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-red-600" />
                            <span className="break-words">
                              {t("settings.asr.installFailed", {
                                error:
                                  asrModelStatus.error ||
                                  asrModelStatus.message ||
                                  t("settings.asr.networkErrorFallback"),
                              })}
                            </span>
                          </div>
                        ) : isModelCancelled ? (
                          <div
                            data-testid="asr-download-cancelled"
                            className="flex items-start gap-2 rounded-lg border border-line bg-white px-3 py-2 text-[11.5px] text-ink-muted"
                          >
                            <span>{t("settings.asr.cancelledHint")}</span>
                          </div>
                        ) : null}
                      </div>
                    )
                  ) : null}
                </div>

                {/* 切好后自动生成字幕 */}
                <label
                  className={cn(
                    "flex items-center justify-between gap-3 rounded-xl border border-line bg-surface-elevated/60 px-3.5 py-2.5",
                    isModelFullyReady ? "cursor-pointer" : "cursor-not-allowed opacity-70"
                  )}
                >
                  <div>
                    <div className="text-[12.5px] font-medium text-ink">
                      {t("settings.asr.autoTranscribe")}
                    </div>
                    <div className="text-[11.5px] text-ink-muted">
                      {isModelFullyReady
                        ? t("settings.asr.autoTranscribeDescReady")
                        : t("settings.asr.autoTranscribeDescMissing")}
                    </div>
                  </div>
                  <ToggleSwitch
                    testId="checkbox-asr-auto-transcribe"
                    disabled={!isModelFullyReady}
                    checked={isModelFullyReady && form.asr_auto_transcribe}
                    onChange={(next) => {
                      if (!isModelFullyReady) return;
                      const prevVal = form.asr_auto_transcribe;
                      setForm({ ...form, asr_auto_transcribe: next });
                      void savePatch(
                        { asr_auto_transcribe: next },
                        {
                          onErrorRevert: () =>
                            setForm((prev) =>
                              prev ? { ...prev, asr_auto_transcribe: prevVal } : prev
                            ),
                        }
                      );
                    }}
                  />
                </label>

                {/* 专有名词表 */}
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
                      {t("settings.asr.hotwords")}
                    </label>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <button
                        type="button"
                        data-testid="btn-import-hotwords"
                        onClick={() => hotwordsFileInputRef.current?.click()}
                        className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-white px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink"
                      >
                        <Upload className="h-3 w-3" />
                        <span>{t("settings.asr.importTxt")}</span>
                      </button>
                      <button
                        type="button"
                        data-testid="btn-export-hotwords"
                        disabled={parsedHotwordsCount === 0}
                        onClick={handleExportHotwords}
                        className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-white px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:cursor-not-allowed disabled:opacity-45"
                      >
                        <Download className="h-3 w-3" />
                        <span>{t("settings.asr.exportTxt")}</span>
                      </button>
                      <button
                        type="button"
                        data-testid="btn-clear-hotwords"
                        disabled={parsedHotwordsCount === 0}
                        onClick={handleClearHotwords}
                        className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-white px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-red-300 hover:bg-red-50 hover:text-red-700 disabled:cursor-not-allowed disabled:opacity-45"
                      >
                        <Trash2 className="h-3 w-3" />
                        <span>{t("settings.asr.clear")}</span>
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
                        {parsedHotwordsCount} / {MAX_ASR_HOTWORDS}
                      </span>
                    </div>
                  </div>
                  <textarea
                    id="asr-hotwords"
                    data-testid="textarea-asr-hotwords"
                    rows={4}
                    value={form.asr_hotwords_text}
                    onFocus={() => {
                      focusedFieldRef.current = "asr_hotwords_text";
                    }}
                    onChange={(e) => handleHotwordsChange(e.target.value)}
                    onBlur={(e) => {
                      if (focusedFieldRef.current === "asr_hotwords_text") {
                        focusedFieldRef.current = null;
                      }
                      if (hotwordsDebounceRef.current !== null) {
                        window.clearTimeout(hotwordsDebounceRef.current);
                        hotwordsDebounceRef.current = null;
                      }
                      commitHotwords(e.target.value);
                    }}
                    placeholder={t("settings.asr.hotwordsPlaceholder")}
                    className={cn(
                      "mt-1.5 w-full resize-y rounded-lg border bg-surface-elevated px-3 py-2 text-[12.5px] leading-relaxed text-ink placeholder:text-ink-muted outline-none focus:border-accent focus:bg-white",
                      fieldErrors.asr_hotwords_text || parsedHotwordsCount > MAX_ASR_HOTWORDS
                        ? "border-red-400"
                        : "border-line"
                    )}
                  />
                  {fieldErrors.asr_hotwords_text ? (
                    <p className="mt-1 text-[11.5px] font-medium text-red-600">
                      {fieldErrors.asr_hotwords_text}
                    </p>
                  ) : (
                    <p className="mt-1 text-[11.5px] text-ink-muted">
                      {t("settings.asr.hotwordsHint", { max: MAX_ASR_HOTWORDS })}
                    </p>
                  )}
                </div>
              </div>
            )}
          </section>

          {/* Section 3: 软件版本 / App & Language */}
          <section
            data-testid="section-app-update"
            className="rounded-xl border border-line bg-surface-panel p-5 shadow-sm"
          >
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line pb-3">
              <div className="flex flex-wrap items-center gap-2">
                <ArrowUpCircle className="h-4 w-4 text-ink-secondary" />
                <h2 className="text-[14px] font-semibold text-ink">
                  {t("settings.section.appVersion")}
                </h2>
                <span
                  data-testid="badge-app-version"
                  className="rounded-md bg-surface-muted px-2 py-0.5 font-mono text-[11px] font-semibold text-ink"
                >
                  {currentVersionTag}
                </span>
                {isSelfUpdateReadyToRestart ? (
                  <span
                    data-testid="badge-update-ready"
                    className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
                  >
                    <CheckCircle2 className="h-3 w-3" />
                    <span>
                      {latestVersionTag
                        ? t("settings.update.readyVersion", { version: latestVersionTag })
                        : t("settings.update.readyGeneric")}
                    </span>
                  </span>
                ) : isSelfUpdateActive ? (
                  <span
                    data-testid="badge-update-downloading"
                    className="inline-flex items-center gap-1 rounded-full bg-sky-50 px-2 py-0.5 text-[11px] font-medium text-sky-700"
                  >
                    <Loader2 className="h-3 w-3 animate-spin" />
                    <span>
                      {latestVersionTag
                        ? t("settings.update.downloadingVersion", { version: latestVersionTag })
                        : t("settings.update.downloadingGeneric")}
                    </span>
                  </span>
                ) : hasNewVersion ? (
                  <span
                    data-testid="badge-update-available"
                    className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
                  >
                    <span>
                      {latestVersionTag
                        ? t("settings.update.availableVersion", { version: latestVersionTag })
                        : t("settings.update.availableGeneric")}
                    </span>
                  </span>
                ) : isUpToDate ? (
                  <span
                    data-testid="badge-up-to-date"
                    className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
                  >
                    <CheckCircle2 className="h-3 w-3" />
                    <span>{t("settings.update.upToDate")}</span>
                  </span>
                ) : null}
              </div>

              {hasNewVersion ? (
                <button
                  type="button"
                  data-testid="btn-open-update-modal"
                  onClick={() => onOpenUpdateModal?.()}
                  className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg bg-zinc-900 px-3.5 text-[12px] font-medium text-white shadow-sm transition-colors hover:bg-zinc-800"
                >
                  <Sparkles className="h-3.5 w-3.5" />
                  <span>{t("update.updateNow")}</span>
                </button>
              ) : null}
            </div>

            <div className="mt-3 space-y-2.5">
              {/* Language switcher row */}
              <div
                data-testid="row-ui-language"
                className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line bg-surface-elevated/60 px-3.5 py-2.5"
              >
                <span className="text-[12.5px] font-medium text-ink">
                  {t("settings.language.label")}
                </span>
                <div
                  role="radiogroup"
                  aria-label={t("settings.language.label")}
                  className="inline-flex items-center gap-0.5 rounded-lg border border-line bg-surface-muted p-0.5"
                >
                  {LANGUAGE_OPTIONS.map((opt) => {
                    const active = languageSetting === opt.value;
                    const label = opt.fixedLabel ?? t("settings.language.auto");
                    return (
                      <button
                        key={opt.value}
                        type="button"
                        role="radio"
                        aria-checked={active}
                        data-testid={`btn-ui-language-${opt.value}`}
                        onClick={() => {
                          if (languageSetting === opt.value) return;
                          const prevLang = languageSetting;
                          setLanguageSetting(opt.value);
                          void savePatch(
                            { ui_language: opt.value },
                            {
                              onErrorRevert: () => setLanguageSetting(prevLang),
                            }
                          );
                        }}
                        className={cn(
                          "h-7 rounded-md px-2.5 text-[12px] font-medium transition-colors",
                          active
                            ? "bg-zinc-900 text-white shadow-sm"
                            : "text-ink-secondary hover:text-ink"
                        )}
                      >
                        {label}
                      </button>
                    );
                  })}
                </div>
              </div>

              <label className="flex cursor-pointer items-center justify-between gap-3 rounded-xl border border-line bg-surface-elevated/60 px-3.5 py-2.5">
                <span className="text-[12.5px] font-medium text-ink">
                  {t("settings.update.autoDownload")}
                </span>
                <ToggleSwitch
                  testId="toggle-auto-download-updates"
                  disabled={settingsQuery.isLoading}
                  checked={autoDownloadUpdates}
                  onChange={(next) => {
                    const prevVal = autoDownloadUpdates;
                    setForm((prev) => (prev ? { ...prev, auto_download_updates: next } : prev));
                    void savePatch(
                      { auto_download_updates: next },
                      {
                        onErrorRevert: () =>
                          setForm((prev) =>
                            prev ? { ...prev, auto_download_updates: prevVal } : prev
                          ),
                      }
                    );
                  }}
                />
              </label>
            </div>
          </section>

          {/* Section 4: 高级 / Advanced（默认折叠） */}
          <section
            data-testid="section-advanced"
            className="rounded-xl border border-line bg-surface-panel shadow-sm"
          >
            <button
              type="button"
              data-testid="btn-toggle-advanced"
              aria-expanded={advancedExpanded}
              onClick={() => setAdvancedExpanded((v) => !v)}
              className="flex w-full items-center justify-between gap-3 px-5 py-4 text-left transition-colors hover:bg-surface-elevated/40"
            >
              <div className="flex items-center gap-2">
                <SlidersHorizontal className="h-4 w-4 text-ink-secondary" />
                <h2 className="text-[14px] font-semibold text-ink">
                  {t("settings.section.advanced")}
                </h2>
              </div>
              <ChevronDown
                className={cn(
                  "h-4 w-4 text-ink-muted transition-transform duration-200",
                  advancedExpanded && "rotate-180"
                )}
              />
            </button>

            {advancedExpanded ? (
              <div className="space-y-6 border-t border-line px-5 py-4">
                {/* 4.1 录制细节（2×2 compact grid） */}
                {form ? (
                  <div>
                    <h3 className="text-[13px] font-semibold text-ink">
                      {t("settings.advanced.recordingDetails")}
                    </h3>
                    <div className="mt-2.5 grid grid-cols-1 gap-3.5 sm:grid-cols-2">
                      <div>
                        <label
                          htmlFor="min-clip-sec"
                          className="block text-[12px] font-medium text-ink"
                        >
                          {t("settings.advanced.minClipSec")}
                        </label>
                        <input
                          id="min-clip-sec"
                          type="number"
                          step="0.5"
                          min="0.5"
                          max="10"
                          value={form.min_clip_sec}
                          onFocus={() => {
                            focusedFieldRef.current = "min_clip_sec";
                          }}
                          onChange={(e) => {
                            setForm({ ...form, min_clip_sec: e.target.value });
                            if (fieldErrors.min_clip_sec) clearFieldError("min_clip_sec");
                          }}
                          onBlur={(e) => {
                            if (focusedFieldRef.current === "min_clip_sec") {
                              focusedFieldRef.current = null;
                            }
                            commitMinClipSec(e.target.value);
                          }}
                          onKeyDown={blurOnEnter}
                          className={cn(
                            "mt-1.5 h-9 w-full rounded-lg border bg-surface-elevated px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent focus:bg-white",
                            fieldErrors.min_clip_sec ? "border-red-400" : "border-line"
                          )}
                        />
                        {fieldErrors.min_clip_sec ? (
                          <p className="mt-1 text-[11px] font-medium text-red-600">
                            {fieldErrors.min_clip_sec}
                          </p>
                        ) : null}
                      </div>

                      <div>
                        <label
                          htmlFor="prebuffer-gop-sec"
                          title={t("settings.advanced.prebufferHint")}
                          className="block text-[12px] font-medium text-ink"
                        >
                          {t("settings.advanced.prebufferSec")}
                        </label>
                        <input
                          id="prebuffer-gop-sec"
                          type="number"
                          step="0.5"
                          min="1"
                          max="10"
                          title={t("settings.advanced.prebufferHint")}
                          value={form.prebuffer_gop_sec}
                          onFocus={() => {
                            focusedFieldRef.current = "prebuffer_gop_sec";
                          }}
                          onChange={(e) => {
                            setForm({ ...form, prebuffer_gop_sec: e.target.value });
                            if (fieldErrors.prebuffer_gop_sec) {
                              clearFieldError("prebuffer_gop_sec");
                            }
                          }}
                          onBlur={(e) => {
                            if (focusedFieldRef.current === "prebuffer_gop_sec") {
                              focusedFieldRef.current = null;
                            }
                            commitPrebufferSec(e.target.value);
                          }}
                          onKeyDown={blurOnEnter}
                          className={cn(
                            "mt-1.5 h-9 w-full rounded-lg border bg-surface-elevated px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent focus:bg-white",
                            fieldErrors.prebuffer_gop_sec ? "border-red-400" : "border-line"
                          )}
                        />
                        {fieldErrors.prebuffer_gop_sec ? (
                          <p className="mt-1 text-[11px] font-medium text-red-600">
                            {fieldErrors.prebuffer_gop_sec}
                          </p>
                        ) : (
                          <p className="mt-1 text-[11px] text-ink-muted">
                            {t("settings.advanced.prebufferHint")}
                          </p>
                        )}
                      </div>

                      <div>
                        <label
                          htmlFor="disk-warn-gb"
                          className="block text-[12px] font-medium text-ink"
                        >
                          {t("settings.advanced.diskWarnGb")}
                        </label>
                        <input
                          id="disk-warn-gb"
                          type="number"
                          step="0.5"
                          min="0.5"
                          value={form.disk_warn_gb}
                          onFocus={() => {
                            focusedFieldRef.current = "disk_warn_gb";
                          }}
                          onChange={(e) => {
                            setForm({ ...form, disk_warn_gb: e.target.value });
                            if (fieldErrors.disk_warn_gb || fieldErrors.disk_stop_gb) {
                              clearFieldError("disk_warn_gb", "disk_stop_gb");
                            }
                          }}
                          onBlur={(e) => {
                            if (focusedFieldRef.current === "disk_warn_gb") {
                              focusedFieldRef.current = null;
                            }
                            commitDiskThresholds(e.target.value, form.disk_stop_gb, "disk_warn_gb");
                          }}
                          onKeyDown={blurOnEnter}
                          className={cn(
                            "mt-1.5 h-9 w-full rounded-lg border bg-surface-elevated px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent focus:bg-white",
                            fieldErrors.disk_warn_gb ? "border-red-400" : "border-line"
                          )}
                        />
                        {fieldErrors.disk_warn_gb ? (
                          <p className="mt-1 text-[11px] font-medium text-red-600">
                            {fieldErrors.disk_warn_gb}
                          </p>
                        ) : null}
                      </div>

                      <div>
                        <label
                          htmlFor="disk-stop-gb"
                          className="block text-[12px] font-medium text-ink"
                        >
                          {t("settings.advanced.diskStopGb")}
                        </label>
                        <input
                          id="disk-stop-gb"
                          type="number"
                          step="0.2"
                          min="0.2"
                          value={form.disk_stop_gb}
                          onFocus={() => {
                            focusedFieldRef.current = "disk_stop_gb";
                          }}
                          onChange={(e) => {
                            setForm({ ...form, disk_stop_gb: e.target.value });
                            if (fieldErrors.disk_stop_gb || fieldErrors.disk_warn_gb) {
                              clearFieldError("disk_stop_gb", "disk_warn_gb");
                            }
                          }}
                          onBlur={(e) => {
                            if (focusedFieldRef.current === "disk_stop_gb") {
                              focusedFieldRef.current = null;
                            }
                            commitDiskThresholds(form.disk_warn_gb, e.target.value, "disk_stop_gb");
                          }}
                          onKeyDown={blurOnEnter}
                          className={cn(
                            "mt-1.5 h-9 w-full rounded-lg border bg-surface-elevated px-2.5 font-mono text-[12.5px] tabular-nums text-ink outline-none focus:border-accent focus:bg-white",
                            fieldErrors.disk_stop_gb ? "border-red-400" : "border-line"
                          )}
                        />
                        {fieldErrors.disk_stop_gb ? (
                          <p className="mt-1 text-[11px] font-medium text-red-600">
                            {fieldErrors.disk_stop_gb}
                          </p>
                        ) : null}
                      </div>
                    </div>
                  </div>
                ) : null}
              </div>
            ) : null}
          </section>
        </div>
      </div>
    </div>
  );
}
