import { useEffect, useRef, useState } from "react";
import mpegts from "mpegts.js";
import {
  AlertTriangle,
  Loader2,
  Radio,
  RefreshCw,
  Tv,
  Volume2,
  VolumeX,
} from "lucide-react";

import { cn, formatBitrate, formatFps } from "@/lib/format";
import { wsStreamUrl } from "@/lib/ws";
import { useRecorderStore } from "@/store/useRecorderStore";

interface StageDimensions {
  width: number;
  height: number;
}

export function AdaptiveLivePlayer() {
  const stageRef = useRef<HTMLDivElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);

  // Select primitives so player lifecycle NEVER depends on record_state or session_id.
  const connectionState = useRecorderStore((s) => s.connection_state);
  const isPreviewing = useRecorderStore((s) => s.connection_state === "previewing");
  const stream = useRecorderStore((s) => s.stream);
  const streamUrlKey = useRecorderStore((s) => s.stream?.stream_url ?? null);
  const bitrateBps = useRecorderStore((s) => s.bitrate_bps);
  const lastError = useRecorderStore((s) => s.last_error);

  const [muted, setMuted] = useState(true);
  const mutedRef = useRef(muted);
  mutedRef.current = muted;

  const [playing, setPlaying] = useState(false);
  const [retryTick, setRetryTick] = useState(0);
  const [stageSize, setStageSize] = useState<StageDimensions>({ width: 0, height: 0 });

  // Observe available stage dimensions so neither portrait nor landscape ever clips or stretches.
  useEffect(() => {
    const el = stageRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const update = () => {
      const rect = el.getBoundingClientRect();
      setStageSize({ width: rect.width, height: rect.height });
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Keep DOM muted property in sync without tearing down player.
  useEffect(() => {
    if (videoRef.current) {
      videoRef.current.muted = muted;
    }
  }, [muted]);

  // Core mpegts.js live FLV player lifecycle.
  // IMPORTANT: Intentionally depends ONLY on [isPreviewing, streamUrlKey, retryTick].
  // Never add record_state or session_id here so M2 start/stop recording causes 0 rebuild / 0 flicker.
  useEffect(() => {
    const el = videoRef.current;
    if (!isPreviewing || !streamUrlKey || !el) {
      setPlaying(false);
      return;
    }

    const features = mpegts.getFeatureList();
    if (!features.mseLivePlayback) {
      return;
    }

    let disposed = false;
    let retryTimer: number | null = null;

    const scheduleRetry = () => {
      if (disposed || retryTimer !== null) return;
      setPlaying(false);
      retryTimer = window.setTimeout(() => {
        retryTimer = null;
        if (!disposed) {
          setRetryTick((n) => n + 1);
        }
      }, 1500);
    };

    const player = mpegts.createPlayer(
      {
        type: "flv",
        isLive: true,
        url: wsStreamUrl(),
      },
      {
        enableStashBuffer: false,
        liveBufferLatencyChasing: true,
        liveBufferLatencyMaxLatency: 2.0,
        liveBufferLatencyMinRemain: 0.3,
      }
    );

    el.muted = mutedRef.current;

    const onPlaying = () => {
      if (!disposed) setPlaying(true);
    };
    const onLoadedMeta = () => {
      void Promise.resolve(el.play()).catch(() => undefined);
    };

    el.addEventListener("playing", onPlaying);
    el.addEventListener("loadedmetadata", onLoadedMeta);
    player.on(mpegts.Events.ERROR, scheduleRetry);
    player.on(mpegts.Events.LOADING_COMPLETE, scheduleRetry);

    player.attachMediaElement(el);
    player.load();
    void Promise.resolve(player.play()).catch(() => undefined);

    return () => {
      disposed = true;
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
      }
      el.removeEventListener("playing", onPlaying);
      el.removeEventListener("loadedmetadata", onLoadedMeta);
      setPlaying(false);
      try {
        player.pause();
        player.unload();
        player.detachMediaElement();
        player.destroy();
      } catch {
        // ignore teardown errors on already-detached MSE buffers
      }
    };
  }, [isPreviewing, streamUrlKey, retryTick]);

  const toggleMute = () => {
    const next = !muted;
    setMuted(next);
    if (videoRef.current) {
      videoRef.current.muted = next;
      if (!next) {
        void Promise.resolve(videoRef.current.play()).catch(() => undefined);
      }
    }
  };

  // Native aspect ratio & bounding axis calculation.
  const displayWidth = stream?.display_width ?? 16;
  const displayHeight = stream?.display_height ?? 9;
  const isPortrait = stream?.orientation === "portrait";
  const aspectRatioCss = `${displayWidth} / ${displayHeight}`;

  const videoRatio = displayWidth / Math.max(1, displayHeight);
  // Account for stage padding (24px total) when comparing aspect ratios.
  const usableW = Math.max(0, stageSize.width - 24);
  const usableH = Math.max(0, stageSize.height - 24);
  const hasStageSize = usableW > 0 && usableH > 0;
  const stageRatio = hasStageSize ? usableW / usableH : 16 / 9;

  // Portrait fits full height centered; landscape fills width, clamping by height only if stage is wider than video.
  const fitByHeight = hasStageSize ? stageRatio >= videoRatio : isPortrait;

  // Quality badge text segments:
  // 竖屏/横屏 · {display_width}×{display_height} · {fps}fps · {VIDEO_CODEC} · {quality_label} · 实时码率
  const liveBitrate = bitrateBps > 0 ? bitrateBps : stream?.bitrate_bps ?? 0;
  const qualitySegments = stream
    ? [
        isPortrait ? "竖屏" : "横屏",
        `${stream.display_width}×${stream.display_height}`,
        formatFps(stream.fps),
        (stream.video_codec || "UNKNOWN").toUpperCase(),
        stream.quality_label ? stream.quality_label.toUpperCase() : null,
        formatBitrate(liveBitrate),
      ].filter((part): part is string => Boolean(part))
    : [];

  const statusMeta = (() => {
    if (connectionState === "previewing") {
      return playing
        ? { label: "实时预览中", dotClass: "bg-emerald-400 animate-pulse" }
        : { label: "缓冲起播中", dotClass: "bg-sky-400 animate-pulse" };
    }
    if (connectionState === "reconnecting") {
      return { label: "断流重连中", dotClass: "bg-amber-400 animate-pulse" };
    }
    if (connectionState === "connecting") {
      return { label: "侦察最高画质中", dotClass: "bg-sky-400 animate-pulse" };
    }
    if (connectionState === "ended") {
      return { label: "直播已结束", dotClass: "bg-zinc-400" };
    }
    return { label: "未连接", dotClass: "bg-zinc-500" };
  })();

  return (
    <div
      ref={stageRef}
      data-testid="adaptive-stage"
      data-orientation={stream?.orientation ?? "none"}
      className="relative flex h-full w-full items-center justify-center overflow-hidden rounded-xl border border-zinc-800/80 bg-surface-stage p-3 shadow-inner"
    >
      {/* Subtle radial vignette for dark cinema stage */}
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 bg-[radial-gradient(ellipse_at_center,rgba(255,255,255,0.035)_0%,rgba(0,0,0,0)_70%)]"
      />

      {/* Top-left quality badge */}
      {stream ? (
        <div
          data-testid="quality-badge"
          className="pointer-events-none absolute left-3 top-3 z-20 flex max-w-[calc(100%-210px)] items-center gap-1.5 rounded-lg border border-white/10 bg-black/70 px-2.5 py-1 text-[11.5px] font-medium text-zinc-100 backdrop-blur-md"
        >
          <Radio className="h-3.5 w-3.5 shrink-0 text-emerald-400" />
          <span className="truncate font-mono tabular-nums tracking-tight">
            {qualitySegments.join(" · ")}
          </span>
        </div>
      ) : null}

      {/* Top-right stream status light & mute/unmute button */}
      <div className="absolute right-3 top-3 z-20 flex items-center gap-1.5">
        <span
          data-testid="stream-status-pill"
          className="inline-flex items-center gap-1.5 rounded-lg border border-white/10 bg-black/70 px-2.5 py-1 text-[11.5px] font-medium text-zinc-200 backdrop-blur-md"
        >
          <span className={cn("h-2 w-2 shrink-0 rounded-full", statusMeta.dotClass)} />
          <span>{statusMeta.label}</span>
        </span>

        {stream ? (
          <button
            type="button"
            data-testid="btn-toggle-mute"
            onClick={toggleMute}
            title={muted ? "开启直播原声" : "静音预览"}
            className={cn(
              "inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-[11.5px] font-medium backdrop-blur-md transition-colors",
              muted
                ? "border-white/10 bg-black/70 text-zinc-200 hover:bg-white/15"
                : "border-emerald-400/40 bg-emerald-500/20 text-emerald-200 hover:bg-emerald-500/30"
            )}
          >
            {muted ? (
              <>
                <VolumeX className="h-3.5 w-3.5" />
                <span>开启声音</span>
              </>
            ) : (
              <>
                <Volume2 className="h-3.5 w-3.5" />
                <span>静音</span>
              </>
            )}
          </button>
        ) : null}
      </div>

      {/* Native portrait/landscape adaptive video frame */}
      {stream ? (
        <div
          data-testid="video-frame"
          data-orientation={stream.orientation}
          style={{ aspectRatio: aspectRatioCss }}
          className={cn(
            "relative z-10 overflow-hidden rounded-lg bg-black shadow-2xl ring-1 ring-white/10 transition-[aspect-ratio] duration-200",
            fitByHeight
              ? "h-full max-h-full w-auto max-w-full"
              : "w-full max-w-full h-auto max-h-full"
          )}
        >
          <video
            ref={videoRef}
            muted={muted}
            playsInline
            className="h-full w-full object-contain bg-black"
          />

          {/* Overlay while buffering / reconnecting */}
          {!playing ? (
            <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-black/65 text-zinc-300 backdrop-blur-[2px]">
              {connectionState === "reconnecting" ? (
                <>
                  <RefreshCw className="h-6 w-6 animate-spin text-amber-400" />
                  <span className="text-[13px] font-medium text-amber-200">
                    流信号暂时中断，正在自动重连…
                  </span>
                </>
              ) : (
                <>
                  <Loader2 className="h-6 w-6 animate-spin text-sky-400" />
                  <span className="text-[12.5px] text-zinc-300">
                    正在接入原生画幅 FLV 预览流…
                  </span>
                </>
              )}
            </div>
          ) : null}
        </div>
      ) : (
        /* Idle / Connecting / Ended dark studio state */
        <div className="relative z-10 flex max-w-md flex-col items-center justify-center px-6 text-center">
          {connectionState === "connecting" ? (
            <>
              <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-2xl border border-sky-400/25 bg-sky-500/10 text-sky-400">
                <Loader2 className="h-6 w-6 animate-spin" />
              </div>
              <p className="text-[14px] font-medium text-zinc-100">
                正在侦察直播间最高原画流…
              </p>
              <p className="mt-1 text-[12px] text-zinc-400">
                自动解析全档位流地址并通过 ffprobe 锁定最高有效分辨率与原生画幅
              </p>
            </>
          ) : connectionState === "ended" ? (
            <>
              <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-2xl border border-zinc-700 bg-zinc-900 text-zinc-400">
                <AlertTriangle className="h-6 w-6 text-amber-400" />
              </div>
              <p className="text-[14px] font-medium text-zinc-100">当前直播间已下播或暂未开播</p>
              {lastError ? (
                <p className="mt-1.5 text-[12px] text-zinc-400">{lastError}</p>
              ) : null}
            </>
          ) : (
            <>
              <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-2xl border border-white/10 bg-zinc-900/90 text-zinc-400">
                <Tv className="h-6 w-6" />
              </div>
              <p className="text-[14px] font-medium text-zinc-100">
                原生画幅无损监播舞台
              </p>
              <p className="mt-1.5 text-[12px] leading-relaxed text-zinc-400">
                在上方输入抖音直播间链接 / 房间号，或从常用直播间快选连接；连接后将按直播源真实宽高与旋转元数据自适应呈现竖屏或横屏画面。
              </p>
              {lastError ? (
                <div className="mt-3 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-200">
                  {lastError}
                </div>
              ) : null}
            </>
          )}
        </div>
      )}
    </div>
  );
}
