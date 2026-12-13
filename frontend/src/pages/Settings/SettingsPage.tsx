import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Bookmark,
  Check,
  CheckCircle2,
  Cpu,
  FolderCog,
  HardDrive,
  Loader2,
  Pencil,
  RefreshCw,
  Save,
  Settings as SettingsIcon,
  ShieldAlert,
  Trash2,
  X,
  XCircle,
} from "lucide-react";

import { api, ApiError } from "@/lib/api";
import { cn, formatShanghaiTime } from "@/lib/format";
import { useRecorderStore } from "@/store/useRecorderStore";
import type { SavedRoom, SettingsUpdateRequest, SliceMode, ToolCheck } from "@/types/api";

interface SettingsFormState {
  recordings_dir: string;
  slice_mode: SliceMode;
  min_clip_sec: string;
  auto_export_tail: boolean;
  prebuffer_gop_sec: string;
  disk_warn_gb: string;
  disk_stop_gb: string;
}

function ToolCheckCard({
  title,
  subtitle,
  check,
  optionalNote,
}: {
  title: string;
  subtitle: string;
  check: ToolCheck;
  optionalNote?: string;
}) {
  return (
    <div className="flex items-start justify-between gap-3 rounded-xl border border-line bg-surface-elevated/60 p-3.5">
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
        ) : (
          <>
            <XCircle className="h-3.5 w-3.5" />
            <span>{optionalNote ? "模拟可跳过" : "异常"}</span>
          </>
        )}
      </span>
    </div>
  );
}

export function SettingsPage() {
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

  const [form, setForm] = useState<SettingsFormState | null>(null);
  const [saveMessage, setSaveMessage] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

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
    });
  }, [settingsQuery.data]);

  const updateSettingsMutation = useMutation({
    mutationFn: (payload: SettingsUpdateRequest) => api.settings.update(payload),
    onSuccess: (updated) => {
      queryClient.setQueryData(["settings"], updated);
      setDiskWarnGb(updated.disk_warn_gb);
      void selfCheckQuery.refetch();
      setSaveMessage({ kind: "ok", text: "设置已保存并立即生效" });
    },
    onError: (err) => {
      setSaveMessage({
        kind: "err",
        text: err instanceof ApiError ? err.detail : "保存设置失败",
      });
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

    updateSettingsMutation.mutate({
      recordings_dir: form.recordings_dir.trim(),
      slice_mode: form.slice_mode,
      min_clip_sec: minClip,
      auto_export_tail: form.auto_export_tail,
      prebuffer_gop_sec: prebuffer,
      disk_warn_gb: warnGb,
      disk_stop_gb: stopGb,
    });
  };

  const startRenameRoom = (room: SavedRoom) => {
    setConfirmDeleteRoomId(null);
    setEditingRoomId(room.room_id);
    setEditingName(room.name || room.room_id);
    setRoomFeedback(null);
  };

  const selfCheck = selfCheckQuery.data;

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
                  <label
                    htmlFor="recordings-dir"
                    className="block text-[12.5px] font-medium text-ink"
                  >
                    录像保存根目录
                  </label>
                  <input
                    id="recordings-dir"
                    type="text"
                    value={form.recordings_dir}
                    onChange={(e) => setForm({ ...form, recordings_dir: e.target.value })}
                    className="mt-1.5 h-9 w-full rounded-lg border border-line bg-surface-elevated px-3 font-mono text-[12.5px] text-ink outline-none focus:border-accent focus:bg-white"
                  />
                  <p className="mt-1 text-[11.5px] text-ink-muted">
                    所有场次的母带（raw/*.flv）与独立切片（clips/*.mp4）均落盘于该目录
                  </p>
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
                          desc: "Apple Silicon 硬件编码精准对齐边界，无首尾冗余帧（V1.1）",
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
                          <div className="text-[12.5px] font-semibold">{opt.title}</div>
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
                                if (e.key === "Enter") {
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

          {/* 3. Host Environment Self-Check */}
          <section className="rounded-xl border border-line bg-surface-panel p-5 shadow-sm">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line pb-3">
              <div className="flex items-center gap-2">
                <Cpu className="h-4 w-4 text-ink-secondary" />
                <div>
                  <h2 className="text-[14px] font-semibold text-ink">本机环境自检</h2>
                  <p className="text-[12px] text-ink-muted">
                    检测正版 Google Chrome、FFmpeg（需 ≥ 6.1 支持 Enhanced FLV hvc1）、ffprobe、磁盘空间与代理环境
                  </p>
                </div>
              </div>
              <button
                type="button"
                data-testid="btn-recheck-env"
                disabled={selfCheckQuery.isFetching}
                onClick={() => void selfCheckQuery.refetch()}
                className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-line bg-surface-elevated px-3 text-[12px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
              >
                <RefreshCw
                  className={cn("h-3.5 w-3.5", selfCheckQuery.isFetching && "animate-spin")}
                />
                <span>重新检测</span>
              </button>
            </div>

            {selfCheckQuery.isLoading ? (
              <div className="flex items-center gap-2 py-8 text-[12.5px] text-ink-muted">
                <Loader2 className="h-4 w-4 animate-spin" />
                <span>正在执行环境检测…</span>
              </div>
            ) : selfCheckQuery.isError || !selfCheck ? (
              <div className="mt-4 rounded-lg border border-red-200 bg-red-50 p-3 text-[12.5px] text-red-700">
                环境自检失败：{selfCheckQuery.error?.message ?? "无法连接后端接口"}
              </div>
            ) : (
              <div className="mt-4 space-y-3">
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  <ToolCheckCard
                    title="Google Chrome"
                    subtitle="抖音直播侦察"
                    check={selfCheck.chrome}
                    optionalNote={
                      !selfCheck.chrome.ok && selfCheck.mode === "sim"
                        ? "当前为模拟模式（sim），无需 Chrome 即可测试"
                        : undefined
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
                          检测到以下代理环境变量，后端启动 Chrome 与 FFmpeg 时会自动剥离以确保直连直播 CDN：
                        </p>
                        <div className="mt-2 flex flex-wrap gap-1.5">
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
                        未检测到 HTTP/HTTPS/ALL_PROXY 代理环境变量，网络直连环境纯净。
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
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
