import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  Captions,
  Check,
  Copy,
  Download,
  Loader2,
  RotateCcw,
  Sparkles,
} from "lucide-react";

import { api, ApiError } from "@/lib/api";
import { cn } from "@/lib/format";
import { toast } from "@/store/useToastStore";
import type {
  SubtitleDetail,
  SubtitleFormat,
  SubtitleSegment,
  SubtitleStatus,
  SubtitleTargetKind,
} from "@/types/api";

export interface SubtitleTarget {
  kind: SubtitleTargetKind;
  id: string;
  status: SubtitleStatus;
  error?: string | null;
  onTriggerTranscribe?: () => Promise<void> | void;
}

export function formatCueTime(ms: number): string {
  const safeMs = Number.isFinite(ms) ? Math.max(0, Math.floor(ms)) : 0;
  const totalSec = Math.floor(safeMs / 1000);
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const seconds = totalSec % 60;
  if (hours > 0) {
    return [hours, minutes, seconds].map((n) => String(n).padStart(2, "0")).join(":");
  }
  return [minutes, seconds].map((n) => String(n).padStart(2, "0")).join(":");
}

export function findActiveSubtitleSegment(
  segments: SubtitleSegment[],
  currentTimeMs: number | null | undefined
): SubtitleSegment | null {
  if (currentTimeMs == null || !Number.isFinite(currentTimeMs) || segments.length === 0) {
    return null;
  }
  for (let i = 0; i < segments.length; i += 1) {
    const seg = segments[i];
    const isLast = i === segments.length - 1;
    if (
      currentTimeMs >= seg.start_ms &&
      (isLast ? currentTimeMs <= seg.end_ms : currentTimeMs < seg.end_ms)
    ) {
      return seg;
    }
  }
  return null;
}

export function subtitleDownloadUrlForTarget(
  target: Pick<SubtitleTarget, "kind" | "id">,
  format: SubtitleFormat
): string {
  return target.kind === "clip"
    ? api.clips.subtitleDownloadUrl(target.id, format)
    : api.sessions.subtitleDownloadUrl(target.id, format);
}

export function useSubtitleDetail(target: SubtitleTarget | null | undefined, enabled: boolean) {
  const queryClient = useQueryClient();
  const targetKind = target?.kind ?? null;
  const targetId = target?.id ?? null;
  const targetStatus = target?.status ?? "idle";

  const query = useQuery<SubtitleDetail>({
    queryKey: ["subtitles", targetKind, targetId],
    queryFn: () => {
      if (!targetKind || !targetId) {
        throw new Error("Missing subtitle target");
      }
      return targetKind === "clip"
        ? api.clips.getSubtitles(targetId)
        : api.sessions.getSubtitles(targetId);
    },
    enabled: enabled && Boolean(targetKind && targetId),
    refetchInterval: (q) => {
      const status = q.state.data?.subtitle_status ?? targetStatus;
      return status === "queued" || status === "running" ? 2000 : false;
    },
  });

  // Refetch immediately whenever parent status transitions (e.g. via WS or trigger)
  useEffect(() => {
    if (!enabled || !targetKind || !targetId) return;
    void queryClient.invalidateQueries({ queryKey: ["subtitles", targetKind, targetId] });
  }, [enabled, queryClient, targetKind, targetId, targetStatus]);

  return query;
}

async function copyTextToClipboard(text: string): Promise<void> {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    await navigator.clipboard.writeText(text);
    return;
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.focus();
  textarea.select();
  const ok = document.execCommand("copy");
  document.body.removeChild(textarea);
  if (!ok) {
    throw new Error("复制失败");
  }
}

export interface SubtitlePanelProps {
  target: SubtitleTarget;
  enabled?: boolean;
  currentTimeMs?: number | null;
  onSeek?: (startMs: number) => void;
  className?: string;
}

export function SubtitlePanel({
  target,
  enabled = true,
  currentTimeMs = null,
  onSeek,
  className,
}: SubtitlePanelProps) {
  const queryClient = useQueryClient();
  const [triggering, setTriggering] = useState(false);
  const [copied, setCopied] = useState(false);
  const segmentRefs = useRef<Map<number, HTMLButtonElement | HTMLDivElement>>(new Map());
  const copyTimerRef = useRef<number | null>(null);

  const detailQuery = useSubtitleDetail(target, enabled);
  const detail = detailQuery.data;

  const effectiveStatus: SubtitleStatus = detail?.subtitle_status ?? target.status;
  const effectiveError = detail?.subtitle_error ?? target.error ?? null;
  const segments = detail?.segments ?? [];
  const isBusy = effectiveStatus === "queued" || effectiveStatus === "running";
  const isReady = effectiveStatus === "ready";
  const isFailed = effectiveStatus === "failed";
  const hasSegments = segments.length > 0;

  const activeSegment = isReady ? findActiveSubtitleSegment(segments, currentTimeMs) : null;
  const activeIndex = activeSegment?.index ?? null;

  useEffect(() => {
    if (activeIndex === null) return;
    const node = segmentRefs.current.get(activeIndex);
    if (node) {
      node.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  }, [activeIndex]);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  const handleTriggerTranscribe = async () => {
    if (triggering || isBusy) return;
    setTriggering(true);
    try {
      if (target.onTriggerTranscribe) {
        await target.onTriggerTranscribe();
      } else if (target.kind === "clip") {
        await api.clips.transcribe(target.id);
        toast.info("已加入切片字幕识别队列，后台离线识别中…");
      } else {
        await api.sessions.transcribe(target.id);
        toast.info("已加入整场字幕识别队列，后台离线识别中…");
      }
      await queryClient.invalidateQueries({ queryKey: ["subtitles", target.kind, target.id] });
    } catch (err) {
      toast.error(err instanceof ApiError ? err.detail : "触发字幕识别失败");
    } finally {
      setTriggering(false);
    }
  };

  const handleCopyFullText = async () => {
    if (!hasSegments) return;
    const fullText = segments.map((s) => s.text).join("\n");
    try {
      await copyTextToClipboard(fullText);
      setCopied(true);
      toast.success("已复制字幕全文到剪贴板");
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => setCopied(false), 1800);
    } catch {
      toast.error("复制到剪贴板失败");
    }
  };

  const srtUrl = subtitleDownloadUrlForTarget(target, "srt");
  const txtUrl = subtitleDownloadUrlForTarget(target, "txt");

  return (
    <div
      data-testid="subtitle-panel"
      data-subtitle-status={effectiveStatus}
      className={cn("flex min-h-0 flex-col bg-zinc-900/95 text-zinc-100", className)}
    >
      {/* Panel header + toolbar */}
      <div className="shrink-0 space-y-2 border-b border-white/10 px-3.5 py-2.5">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <Captions className="h-3.5 w-3.5 text-emerald-400" />
            <span className="text-[12.5px] font-semibold text-white">离线字幕</span>
            {isReady ? (
              <span className="rounded bg-emerald-500/20 px-1.5 py-0.5 font-mono text-[10.5px] font-medium text-emerald-300">
                {segments.length} 句
              </span>
            ) : isBusy ? (
              <span className="inline-flex items-center gap-1 rounded bg-sky-500/20 px-1.5 py-0.5 text-[10.5px] font-medium text-sky-200">
                <Loader2 className="h-2.5 w-2.5 animate-spin" />
                <span>{effectiveStatus === "queued" ? "排队中" : "识别中"}</span>
              </span>
            ) : isFailed ? (
              <span className="rounded bg-red-500/20 px-1.5 py-0.5 text-[10.5px] font-medium text-red-200">
                失败
              </span>
            ) : (
              <span className="rounded bg-white/10 px-1.5 py-0.5 text-[10.5px] text-zinc-400">
                未识别
              </span>
            )}
          </div>

          {detail?.model ? (
            <span
              className="max-w-[140px] truncate font-mono text-[10.5px] text-zinc-400"
              title={detail.model}
            >
              {detail.model}
            </span>
          ) : null}
        </div>

        {/* Action buttons */}
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            data-testid="btn-subtitle-panel-transcribe"
            disabled={triggering || isBusy}
            onClick={() => void handleTriggerTranscribe()}
            className={cn(
              "inline-flex h-7 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50",
              isReady
                ? "border-white/15 bg-white/5 text-zinc-200 hover:bg-white/15"
                : "border-emerald-400/40 bg-emerald-500/20 text-emerald-200 hover:bg-emerald-500/30"
            )}
          >
            {triggering || isBusy ? (
              <Loader2 className="h-3 w-3 animate-spin" />
            ) : isReady || isFailed ? (
              <RotateCcw className="h-3 w-3" />
            ) : (
              <Sparkles className="h-3 w-3" />
            )}
            <span>{isReady || isFailed ? "重新识别" : "识别字幕"}</span>
          </button>

          <button
            type="button"
            data-testid="btn-subtitle-panel-copy"
            disabled={!isReady || !hasSegments}
            onClick={() => void handleCopyFullText()}
            className="inline-flex h-7 items-center gap-1 rounded-md border border-white/15 bg-white/5 px-2 text-[11px] font-medium text-zinc-200 transition-colors hover:bg-white/15 disabled:cursor-not-allowed disabled:opacity-40"
          >
            {copied ? (
              <Check className="h-3 w-3 text-emerald-400" />
            ) : (
              <Copy className="h-3 w-3" />
            )}
            <span>{copied ? "已复制" : "复制全文"}</span>
          </button>

          {isReady ? (
            <>
              <a
                href={srtUrl}
                download={detail?.subtitle_srt_name ?? undefined}
                data-testid="btn-subtitle-panel-download-srt"
                className="inline-flex h-7 items-center gap-1 rounded-md border border-white/15 bg-white/5 px-2 font-mono text-[11px] font-medium text-zinc-200 transition-colors hover:bg-white/15"
              >
                <Download className="h-3 w-3" />
                <span>.SRT</span>
              </a>
              <a
                href={txtUrl}
                download={detail?.subtitle_txt_name ?? undefined}
                data-testid="btn-subtitle-panel-download-txt"
                className="inline-flex h-7 items-center gap-1 rounded-md border border-white/15 bg-white/5 px-2 font-mono text-[11px] font-medium text-zinc-200 transition-colors hover:bg-white/15"
              >
                <Download className="h-3 w-3" />
                <span>.TXT</span>
              </a>
            </>
          ) : null}
        </div>
      </div>

      {/* Body */}
      <div className="min-h-0 flex-1 overflow-y-auto p-3">
        {detailQuery.isLoading && !detail ? (
          <div className="flex h-full min-h-[180px] flex-col items-center justify-center gap-2 text-center text-[12px] text-zinc-400">
            <Loader2 className="h-5 w-5 animate-spin text-zinc-300" />
            <span>正在读取字幕信息…</span>
          </div>
        ) : isBusy ? (
          <div className="flex h-full min-h-[200px] flex-col items-center justify-center gap-3 px-4 text-center">
            <div className="flex h-11 w-11 items-center justify-center rounded-full bg-sky-500/15 text-sky-300 ring-1 ring-sky-400/30">
              <Loader2 className="h-5 w-5 animate-spin" />
            </div>
            <div>
              <p className="text-[13px] font-medium text-white">
                {effectiveStatus === "queued"
                  ? "字幕任务已排队，等待后台识别…"
                  : "Qwen3-ASR 离线高精度识别中…"}
              </p>
              <p className="mt-1 text-[11.5px] leading-relaxed text-zinc-400">
                本机 MLX 串行推理，完成后将自动刷新并支持点击时间轴跳转
              </p>
            </div>
          </div>
        ) : isFailed ? (
          <div className="flex h-full min-h-[200px] flex-col items-center justify-center gap-3 px-4 text-center">
            <div className="flex h-10 w-10 items-center justify-center rounded-full bg-red-500/15 text-red-300 ring-1 ring-red-400/30">
              <AlertCircle className="h-5 w-5" />
            </div>
            <div className="max-w-xs space-y-1">
              <p className="text-[13px] font-medium text-red-200">字幕识别失败</p>
              <p className="break-words text-[11.5px] leading-relaxed text-zinc-400">
                {effectiveError || "请检查系统设置中的 Qwen3-ASR 模型路径与运行环境"}
              </p>
            </div>
            <button
              type="button"
              disabled={triggering}
              onClick={() => void handleTriggerTranscribe()}
              className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-red-600 px-3 text-[12px] font-medium text-white transition-colors hover:bg-red-500 disabled:opacity-50"
            >
              {triggering ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <RotateCcw className="h-3.5 w-3.5" />
              )}
              <span>重试字幕识别</span>
            </button>
          </div>
        ) : !isReady ? (
          <div className="flex h-full min-h-[200px] flex-col items-center justify-center gap-3 px-4 text-center">
            <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-white/5 text-zinc-300 ring-1 ring-white/10">
              <Captions className="h-5 w-5" />
            </div>
            <div className="max-w-xs space-y-1">
              <p className="text-[13px] font-medium text-white">尚未生成离线字幕</p>
              <p className="text-[11.5px] leading-relaxed text-zinc-400">
                使用本机 Silero VAD + Qwen3-ASR 生成带时间轴的高精度中文/中英字幕
              </p>
            </div>
            <button
              type="button"
              data-testid="btn-subtitle-start-cta"
              disabled={triggering}
              onClick={() => void handleTriggerTranscribe()}
              className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-emerald-500 px-3.5 text-[12px] font-semibold text-zinc-950 shadow-sm transition-colors hover:bg-emerald-400 disabled:opacity-50"
            >
              {triggering ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Sparkles className="h-3.5 w-3.5" />
              )}
              <span>开始高精度字幕识别（Qwen3-ASR）</span>
            </button>
          </div>
        ) : !hasSegments ? (
          <div className="flex h-full min-h-[180px] flex-col items-center justify-center gap-2 px-4 text-center text-[12px] text-zinc-400">
            <p className="font-medium text-zinc-200">未检测到清晰人声语音内容</p>
            <p className="text-[11.5px]">该片段可能仅含背景音乐或静音，可尝试调整设置后重新识别。</p>
          </div>
        ) : (
          <div className="space-y-1.5" data-testid="subtitle-segments-list">
            {onSeek ? (
              <p className="px-1 pb-1 text-[11px] text-zinc-500">
                点击任意字幕句即可跳转视频至对应时间点播放
              </p>
            ) : null}
            {segments.map((seg) => {
              const isActive = activeIndex === seg.index;
              const rowClass = cn(
                "w-full rounded-lg border px-2.5 py-2 text-left transition-colors",
                isActive
                  ? "border-emerald-400/60 bg-emerald-500/15 text-white"
                  : "border-white/5 bg-white/[0.03] text-zinc-200 hover:border-white/15 hover:bg-white/[0.07]"
              );

              if (onSeek) {
                return (
                  <button
                    key={seg.index}
                    ref={(el) => {
                      if (el) segmentRefs.current.set(seg.index, el);
                      else segmentRefs.current.delete(seg.index);
                    }}
                    type="button"
                    data-testid={`subtitle-segment-${seg.index}`}
                    data-active={isActive ? "true" : "false"}
                    onClick={() => onSeek(seg.start_ms)}
                    className={rowClass}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span
                        className={cn(
                          "font-mono text-[10.5px] tabular-nums",
                          isActive ? "font-semibold text-emerald-300" : "text-zinc-400"
                        )}
                      >
                        {formatCueTime(seg.start_ms)} → {formatCueTime(seg.end_ms)}
                      </span>
                      <span className="font-mono text-[10px] text-zinc-500">#{seg.index}</span>
                    </div>
                    <p className="mt-1 text-[12.5px] leading-relaxed">{seg.text}</p>
                  </button>
                );
              }

              return (
                <div
                  key={seg.index}
                  ref={(el) => {
                    if (el) segmentRefs.current.set(seg.index, el);
                    else segmentRefs.current.delete(seg.index);
                  }}
                  data-testid={`subtitle-segment-${seg.index}`}
                  className={rowClass}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-[10.5px] tabular-nums text-zinc-400">
                      {formatCueTime(seg.start_ms)} → {formatCueTime(seg.end_ms)}
                    </span>
                    <span className="font-mono text-[10px] text-zinc-500">#{seg.index}</span>
                  </div>
                  <p className="mt-1 text-[12.5px] leading-relaxed">{seg.text}</p>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
