import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { Bookmark, Maximize2, Minus, Plus, RotateCcw, ZoomIn, ZoomOut } from "lucide-react";

import { useI18n } from "@/i18n";
import {
  cn,
  formatDurationMs,
  formatRulerTickMs,
  formatTimecodeTenths,
} from "@/lib/format";
import type { FilmstripThumb, Mark } from "@/types/api";

const MIN_ZOOM = 1;
const MAX_ZOOM = 20;
const PADDING_X = 16;
const HANDLE_WIDTH = 14;
const SNAP_THRESHOLD_PX = 10;
const EDGE_AUTO_SCROLL_ZONE_PX = 36;
const TICK_INTERVALS_SEC = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600] as const;

type DragKind = "start" | "end" | "playhead";

interface ActiveDragState {
  kind: DragKind;
  pointerId: number;
  grabOffsetPx: number;
  lastMs: number;
  lastClientX: number;
}

export interface TrackTrimTimelineProps {
  totalMs: number;
  startMs: number;
  endMs: number;
  playheadMs: number;
  marks: Mark[];
  thumbs: FilmstripThumb[];
  filmstripDurationMs?: number;
  filmstripLoading?: boolean;
  isRecording?: boolean;
  minDurationMs?: number;
  onChangeRange: (nextStartMs: number, nextEndMs: number, activeHandle: "start" | "end") => void;
  onSeek: (nextPlayheadMs: number) => void;
  onAddMark: (tsMs: number) => Promise<void> | void;
  onDeleteMark: (mark: Mark) => Promise<void> | void;
  onDragStart?: () => void;
  onDragEnd?: (finalMs: number) => void;
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

function applyMagneticSnap(
  rawMs: number,
  minMs: number,
  maxMs: number,
  pxPerMs: number,
  manualMarks: Mark[],
  snapEnabled: boolean
): { ms: number; snappedMarkId: string | null } {
  const clamped = clamp(Math.round(rawMs), minMs, maxMs);
  if (!snapEnabled || pxPerMs <= 0 || manualMarks.length === 0) {
    return { ms: clamped, snappedMarkId: null };
  }

  const rawPx = clamped * pxPerMs;
  let bestDistPx = SNAP_THRESHOLD_PX + 0.001;
  let bestMark: Mark | null = null;

  for (const mark of manualMarks) {
    if (mark.kind !== "mark") continue;
    if (mark.ts_ms < minMs || mark.ts_ms > maxMs) continue;
    const markPx = mark.ts_ms * pxPerMs;
    const distPx = Math.abs(markPx - rawPx);
    if (distPx <= SNAP_THRESHOLD_PX && distPx < bestDistPx) {
      bestDistPx = distPx;
      bestMark = mark;
    }
  }

  if (bestMark) {
    return { ms: bestMark.ts_ms, snappedMarkId: bestMark.id };
  }
  return { ms: clamped, snappedMarkId: null };
}

function FilmstripTile({ url }: { url: string }) {
  const [loaded, setLoaded] = useState(false);
  const [failed, setFailed] = useState(false);

  return (
    <div className="relative h-full min-w-0 flex-1 overflow-hidden border-r border-white/5 bg-zinc-900 last:border-r-0">
      {!failed ? (
        <img
          src={url}
          alt=""
          draggable={false}
          onLoad={() => setLoaded(true)}
          onError={() => setFailed(true)}
          className={cn(
            "h-full w-full select-none object-cover transition-opacity duration-200",
            loaded ? "opacity-100" : "opacity-0"
          )}
        />
      ) : null}
    </div>
  );
}

export function TrackTrimTimeline({
  totalMs,
  startMs,
  endMs,
  playheadMs,
  marks,
  thumbs,
  filmstripDurationMs = 0,
  filmstripLoading = false,
  isRecording = false,
  minDurationMs = 1000,
  onChangeRange,
  onSeek,
  onAddMark,
  onDeleteMark,
  onDragStart,
  onDragEnd,
}: TrackTrimTimelineProps) {
  const { t } = useI18n();

  const safeTotalMs = Math.max(totalMs, endMs, minDurationMs, 1000);

  // Lock base duration on open so live recording extends freely to the RIGHT
  // at a fixed px/ms scale without shrinking or shifting the user's viewport/selection.
  const [baseDurationMs, setBaseDurationMs] = useState<number>(() => safeTotalMs);
  const [snapEnabled, setSnapEnabled] = useState(true);
  const [zoom, setZoom] = useState(1);
  const [viewportWidth, setViewportWidth] = useState(720);
  const [activeDrag, setActiveDrag] = useState<DragKind | null>(null);
  const [snappedMarkId, setSnappedMarkId] = useState<string | null>(null);
  const [hoveredMarkId, setHoveredMarkId] = useState<string | null>(null);
  const [laneHoverMs, setLaneHoverMs] = useState<number | null>(null);
  const [scrollLeft, setScrollLeft] = useState(0);

  const scrollContainerRef = useRef<HTMLDivElement | null>(null);
  const trackAreaRef = useRef<HTMLDivElement | null>(null);
  const dragRef = useRef<ActiveDragState | null>(null);
  const autoScrollRafRef = useRef<number | null>(null);
  const autoScrollLastTsRef = useRef<number | null>(null);
  const zoomRef = useRef(zoom);
  const baseDurationMsRef = useRef(baseDurationMs);
  const safeTotalMsRef = useRef(safeTotalMs);
  const pendingScrollLeftRef = useRef<number | null>(null);

  zoomRef.current = zoom;
  baseDurationMsRef.current = baseDurationMs;
  safeTotalMsRef.current = safeTotalMs;

  // For non-recording (stopped) sessions, adopt true duration once preview metadata loads.
  // While actively recording, keep baseDurationMs frozen so the track only extends rightward.
  useEffect(() => {
    if (!isRecording && safeTotalMs > baseDurationMs) {
      setBaseDurationMs(safeTotalMs);
    }
  }, [isRecording, safeTotalMs, baseDurationMs]);

  const manualMarks = useMemo(
    () =>
      marks
        .filter((m) => m.kind === "mark")
        .slice()
        .sort((a, b) => a.ts_ms - b.ts_ms),
    [marks]
  );

  // Measure scroll container viewport width responsively
  useEffect(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    const updateWidth = () => {
      const nextWidth = el.clientWidth;
      if (nextWidth > 0) {
        setViewportWidth(nextWidth);
      }
    };
    updateWidth();
    const observer = new ResizeObserver(updateWidth);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  // Fixed px/ms derived from locked baseDurationMs * zoom; total track width grows rightward.
  const baseTrackWidthPx = Math.max(120, viewportWidth - PADDING_X * 2);
  const minZoom = Math.min(MIN_ZOOM, Math.max(0.05, baseDurationMs / safeTotalMs));
  const minZoomRef = useRef(minZoom);
  minZoomRef.current = minZoom;

  const pxPerMs = (baseTrackWidthPx / Math.max(baseDurationMs, 1000)) * zoom;
  const trackWidthPx = Math.max(baseTrackWidthPx, Math.round(safeTotalMs * pxPerMs));
  const innerWidthPx = trackWidthPx + PADDING_X * 2;
  const hasExtendedTail = trackWidthPx > baseTrackWidthPx + 2;

  // Apply deferred scrollLeft right after zoom DOM width commits
  useLayoutEffect(() => {
    if (pendingScrollLeftRef.current === null) return;
    const container = scrollContainerRef.current;
    if (container) {
      container.scrollLeft = pendingScrollLeftRef.current;
      setScrollLeft(container.scrollLeft);
    }
    pendingScrollLeftRef.current = null;
  }, [zoom, baseDurationMs, innerWidthPx]);

  // CapCut-style smooth continuous trackpad & wheel gestures on the timeline:
  // - Trackpad two-finger vertical swipe / mouse wheel / pinch (ctrl/meta) -> continuous cursor-anchored zoom
  // - Trackpad two-finger horizontal swipe -> native smooth horizontal pan
  // - Shift + wheel -> horizontal pan
  useEffect(() => {
    const container = scrollContainerRef.current;
    if (!container) return;

    const handleWheel = (e: WheelEvent) => {
      const isPinchOrMod = e.ctrlKey || e.metaKey;

      // Normalize deltaY across pixel (0), line (1), and page (2) wheel modes
      const modeScale = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 100 : 1;
      const normDeltaY = e.deltaY * modeScale;
      const normDeltaX = e.deltaX * modeScale;

      // Shift + vertical wheel -> horizontal scroll for traditional wheel mice
      if (e.shiftKey && !isPinchOrMod && Math.abs(normDeltaY) > 0) {
        e.preventDefault();
        container.scrollLeft += normDeltaY;
        setScrollLeft(container.scrollLeft);
        return;
      }

      // Predominantly horizontal two-finger swipe without modifier -> allow native horizontal pan
      if (!isPinchOrMod && Math.abs(normDeltaX) > Math.abs(normDeltaY)) {
        return;
      }

      if (Math.abs(normDeltaY) < 0.01) {
        return;
      }

      e.preventDefault();
      e.stopPropagation();

      const rect = container.getBoundingClientRect();
      const vpW = container.clientWidth || rect.width;
      const baseTrackW = Math.max(120, vpW - PADDING_X * 2);
      const baseDur = Math.max(baseDurationMsRef.current, 1000);
      const cursorViewportX = e.clientX - rect.left;

      const curPxPerMs = (baseTrackW / baseDur) * zoomRef.current;
      const cursorMs = clamp(
        (container.scrollLeft + cursorViewportX - PADDING_X) / curPxPerMs,
        0,
        safeTotalMsRef.current
      );

      // Continuous exponential zoom proportional to swipe distance (no coarse 1x/2x steps)
      const clampedDelta = clamp(normDeltaY, -180, 180);
      const sensitivity = isPinchOrMod ? 0.012 : 0.0045;
      const factor = Math.exp(-clampedDelta * sensitivity);
      const nextZoom = clamp(
        Math.round(zoomRef.current * factor * 1000) / 1000,
        minZoomRef.current,
        MAX_ZOOM
      );
      if (Math.abs(nextZoom - zoomRef.current) < 0.001) return;

      const nextPxPerMs = (baseTrackW / baseDur) * nextZoom;
      pendingScrollLeftRef.current = Math.max(
        0,
        cursorMs * nextPxPerMs + PADDING_X - cursorViewportX
      );
      setZoom(nextZoom);
    };

    container.addEventListener("wheel", handleWheel, { passive: false });
    return () => container.removeEventListener("wheel", handleWheel);
  }, []);

  const msToPx = useCallback(
    (ms: number) => clamp(ms * pxPerMs, 0, trackWidthPx),
    [pxPerMs, trackWidthPx]
  );

  const pxToMs = useCallback(
    (px: number) => Math.round(clamp(px / pxPerMs, 0, safeTotalMs)),
    [pxPerMs, safeTotalMs]
  );

  const applyZoomWithCenter = useCallback(
    (nextZoomRaw: number, centerMs?: number) => {
      const nextZoom = clamp(
        Math.round(nextZoomRaw * 100) / 100,
        minZoomRef.current,
        MAX_ZOOM
      );
      const container = scrollContainerRef.current;
      if (!container) {
        setZoom(nextZoom);
        return;
      }
      const vpW = container.clientWidth || viewportWidth;
      const baseTrackW = Math.max(120, vpW - PADDING_X * 2);
      const baseDur = Math.max(baseDurationMsRef.current, 1000);
      const curPxPerMs = (baseTrackW / baseDur) * zoomRef.current;
      const anchorMs =
        centerMs !== undefined
          ? clamp(centerMs, 0, safeTotalMsRef.current)
          : clamp((container.scrollLeft + vpW / 2 - PADDING_X) / curPxPerMs, 0, safeTotalMsRef.current);

      const nextPxPerMs = (baseTrackW / baseDur) * nextZoom;
      const nextScroll = Math.max(0, anchorMs * nextPxPerMs + PADDING_X - vpW / 2);

      if (Math.abs(nextZoom - zoomRef.current) < 0.001) {
        container.scrollLeft = nextScroll;
        setScrollLeft(container.scrollLeft);
      } else {
        pendingScrollLeftRef.current = nextScroll;
        setZoom(nextZoom);
      }
    },
    [viewportWidth]
  );

  const handleZoomFit = useCallback(() => {
    const selectionMs = Math.max(minDurationMs, endMs - startMs);
    const desired = (Math.max(baseDurationMsRef.current, 1000) / selectionMs) * 0.65;
    const midMs = (startMs + endMs) / 2;
    applyZoomWithCenter(desired, midMs);
  }, [applyZoomWithCenter, endMs, minDurationMs, startMs]);

  const handleZoomReset = useCallback(() => {
    const container = scrollContainerRef.current;
    const latestTotal = safeTotalMsRef.current;
    const needsRebase = latestTotal !== baseDurationMsRef.current;
    if (zoomRef.current === MIN_ZOOM && !needsRebase) {
      if (container) container.scrollLeft = 0;
      return;
    }
    pendingScrollLeftRef.current = 0;
    if (needsRebase) {
      setBaseDurationMs(latestTotal);
    }
    setZoom(MIN_ZOOM);
  }, []);

  // Adaptive time ticks based on fixed px/sec (existing ticks never jump as recording grows)
  const rulerTicks = useMemo(() => {
    if (safeTotalMs <= 0 || pxPerMs <= 0) return [];
    const pxPerSec = pxPerMs * 1000;
    const intervalSec =
      TICK_INTERVALS_SEC.find((sec) => sec * pxPerSec >= 68) ??
      TICK_INTERVALS_SEC[TICK_INTERVALS_SEC.length - 1];
    const intervalMs = intervalSec * 1000;
    const showHours = safeTotalMs >= 3600_000;
    const ticks: Array<{ ms: number; px: number; label: string }> = [];

    for (let ms = 0; ms <= safeTotalMs; ms += intervalMs) {
      const px = ms * pxPerMs;
      ticks.push({ ms, px, label: formatRulerTickMs(ms, showHours) });
    }
    // For static (stopped) sessions, add final endpoint tick if it doesn't collide
    if (!isRecording) {
      const last = ticks[ticks.length - 1];
      if (!last || trackWidthPx - last.px >= 48) {
        ticks.push({
          ms: safeTotalMs,
          px: trackWidthPx,
          label: formatRulerTickMs(safeTotalMs, showHours),
        });
      }
    }
    return ticks;
  }, [isRecording, pxPerMs, safeTotalMs, trackWidthPx]);

  const startPx = msToPx(startMs);
  const endPx = msToPx(endMs);
  const playheadPx = msToPx(playheadMs);

  // Keep fresh drag evaluation parameters in a ref for the 60/120Hz edge auto-scroll rAF loop
  const dragEvalRef = useRef({
    startMs,
    endMs,
    safeTotalMs,
    minDurationMs,
    pxPerMs,
    manualMarks,
    snapEnabled,
    onChangeRange,
    onSeek,
  });
  dragEvalRef.current = {
    startMs,
    endMs,
    safeTotalMs,
    minDurationMs,
    pxPerMs,
    manualMarks,
    snapEnabled,
    onChangeRange,
    onSeek,
  };

  const evaluateDragAtClientX = useCallback((clientX: number) => {
    const drag = dragRef.current;
    const trackEl = trackAreaRef.current;
    if (!drag || !trackEl) return;

    const {
      startMs: curStartMs,
      endMs: curEndMs,
      safeTotalMs: curTotalMs,
      minDurationMs: curMinDurMs,
      pxPerMs: curPxPerMs,
      manualMarks: curMarks,
      snapEnabled: curSnap,
      onChangeRange: emitRange,
      onSeek: emitSeek,
    } = dragEvalRef.current;

    if (curPxPerMs <= 0) return;

    const rect = trackEl.getBoundingClientRect();
    const rawPx = clientX - rect.left - drag.grabOffsetPx;
    const rawMs = rawPx / curPxPerMs;

    if (drag.kind === "start") {
      const maxAllowed = Math.max(0, curEndMs - curMinDurMs);
      const snapped = applyMagneticSnap(rawMs, 0, maxAllowed, curPxPerMs, curMarks, curSnap);
      drag.lastMs = snapped.ms;
      setSnappedMarkId(snapped.snappedMarkId);
      emitRange(snapped.ms, curEndMs, "start");
      emitSeek(snapped.ms);
    } else if (drag.kind === "end") {
      const minAllowed = Math.min(curTotalMs, curStartMs + curMinDurMs);
      const snapped = applyMagneticSnap(
        rawMs,
        minAllowed,
        curTotalMs,
        curPxPerMs,
        curMarks,
        curSnap
      );
      drag.lastMs = snapped.ms;
      setSnappedMarkId(snapped.snappedMarkId);
      emitRange(curStartMs, snapped.ms, "end");
      emitSeek(snapped.ms);
    } else {
      const clampedMs = clamp(Math.round(rawMs), 0, curTotalMs);
      drag.lastMs = clampedMs;
      emitSeek(clampedMs);
    }
  }, []);

  const stopAutoScroll = useCallback(() => {
    if (autoScrollRafRef.current !== null) {
      window.cancelAnimationFrame(autoScrollRafRef.current);
      autoScrollRafRef.current = null;
    }
    autoScrollLastTsRef.current = null;
  }, []);

  const ensureAutoScrollRunning = useCallback(() => {
    if (autoScrollRafRef.current !== null) return;

    const step = (ts: number) => {
      const drag = dragRef.current;
      const container = scrollContainerRef.current;
      if (!drag || !container) {
        autoScrollRafRef.current = null;
        autoScrollLastTsRef.current = null;
        return;
      }

      const prevTs = autoScrollLastTsRef.current ?? ts;
      const dtSec = clamp((ts - prevTs) / 1000, 0.004, 0.05);
      autoScrollLastTsRef.current = ts;

      const maxScroll = Math.max(0, container.scrollWidth - container.clientWidth);
      if (maxScroll > 0) {
        const rect = container.getBoundingClientRect();
        const rightEdge = rect.right - EDGE_AUTO_SCROLL_ZONE_PX;
        const leftEdge = rect.left + EDGE_AUTO_SCROLL_ZONE_PX;

        let deltaPx = 0;
        if (drag.lastClientX > rightEdge && container.scrollLeft < maxScroll) {
          const overshoot = drag.lastClientX - rightEdge;
          const intensity = clamp(overshoot / 84, 0.15, 1);
          const speedPxPerSec = 180 + intensity * intensity * 920;
          deltaPx = speedPxPerSec * dtSec;
        } else if (drag.lastClientX < leftEdge && container.scrollLeft > 0) {
          const overshoot = leftEdge - drag.lastClientX;
          const intensity = clamp(overshoot / 84, 0.15, 1);
          const speedPxPerSec = 180 + intensity * intensity * 920;
          deltaPx = -(speedPxPerSec * dtSec);
        }

        if (deltaPx !== 0) {
          const prevScroll = container.scrollLeft;
          const nextScroll = clamp(prevScroll + deltaPx, 0, maxScroll);
          if (Math.abs(nextScroll - prevScroll) >= 0.25) {
            container.scrollLeft = nextScroll;
            setScrollLeft(container.scrollLeft);
            evaluateDragAtClientX(drag.lastClientX);
          }
        }
      }

      autoScrollRafRef.current = window.requestAnimationFrame(step);
    };

    autoScrollRafRef.current = window.requestAnimationFrame(step);
  }, [evaluateDragAtClientX]);

  useEffect(() => {
    return () => stopAutoScroll();
  }, [stopAutoScroll]);

  const beginDrag = (kind: DragKind, e: ReactPointerEvent<HTMLElement>) => {
    if (e.button !== 0) return;
    const trackEl = trackAreaRef.current;
    if (!trackEl) return;

    e.stopPropagation();
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);

    const rect = trackEl.getBoundingClientRect();
    const pointerX = e.clientX - rect.left;

    let grabOffsetPx = 0;
    let initialMs = playheadMs;
    if (kind === "start") {
      grabOffsetPx = pointerX - startPx;
      initialMs = startMs;
    } else if (kind === "end") {
      grabOffsetPx = pointerX - endPx;
      initialMs = endMs;
    } else {
      initialMs = pxToMs(pointerX);
      onSeek(initialMs);
    }

    dragRef.current = {
      kind,
      pointerId: e.pointerId,
      grabOffsetPx,
      lastMs: initialMs,
      lastClientX: e.clientX,
    };
    setActiveDrag(kind);
    setSnappedMarkId(null);
    setLaneHoverMs(null);
    onDragStart?.();
    ensureAutoScrollRunning();
  };

  const handleDragMove = (e: ReactPointerEvent<HTMLElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== e.pointerId) return;
    drag.lastClientX = e.clientX;
    evaluateDragAtClientX(e.clientX);
  };

  const finishDrag = (e: ReactPointerEvent<HTMLElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== e.pointerId) return;
    stopAutoScroll();
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
    const finalMs = drag.lastMs;
    dragRef.current = null;
    setActiveDrag(null);
    setSnappedMarkId(null);
    onDragEnd?.(finalMs);
  };

  const handleHandleKeyDown = (kind: "start" | "end", e: ReactKeyboardEvent<HTMLDivElement>) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    e.stopPropagation();
    const stepMs = e.shiftKey ? 2000 : 500;
    const delta = e.key === "ArrowRight" ? stepMs : -stepMs;
    if (kind === "start") {
      const next = clamp(startMs + delta, 0, Math.max(0, endMs - minDurationMs));
      onChangeRange(next, endMs, "start");
      onSeek(next);
    } else {
      const next = clamp(endMs + delta, Math.min(safeTotalMs, startMs + minDurationMs), safeTotalMs);
      onChangeRange(startMs, next, "end");
      onSeek(next);
    }
  };

  const handleMarkLaneMouseMove = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (activeDrag !== null) return;
    const trackEl = trackAreaRef.current;
    if (!trackEl) return;
    const rect = trackEl.getBoundingClientRect();
    const px = clamp(e.clientX - rect.left, 0, trackWidthPx);
    setLaneHoverMs(pxToMs(px));
  };

  const handleMarkLaneClick = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (activeDrag !== null || hoveredMarkId !== null) return;
    const trackEl = trackAreaRef.current;
    if (!trackEl) return;
    const rect = trackEl.getBoundingClientRect();
    const px = clamp(e.clientX - rect.left, 0, trackWidthPx);
    const tsMs = pxToMs(px);
    void onAddMark(tsMs);
  };

  const activeTooltipMs =
    activeDrag === "start" ? startMs : activeDrag === "end" ? endMs : playheadMs;
  const activeTooltipPx =
    activeDrag === "start" ? startPx : activeDrag === "end" ? endPx : playheadPx;
  const visibleLeftTrackPx = Math.max(0, scrollLeft - PADDING_X);
  const visibleRightTrackPx = Math.min(trackWidthPx, scrollLeft + viewportWidth - PADDING_X);
  const tooltipMinPx = Math.min(trackWidthPx - 44, visibleLeftTrackPx + 44);
  const tooltipMaxPx = Math.max(tooltipMinPx, visibleRightTrackPx - 44);
  const clampedTooltipPx = clamp(activeTooltipPx, tooltipMinPx, tooltipMaxPx);

  const canScrollLeft = scrollLeft > 2;
  const canScrollRight = innerWidthPx - (scrollLeft + viewportWidth) > 2;

  const roundedDisplayZoom = Math.round(zoom * 10) / 10;
  const zoomLabel = `${Number.isInteger(roundedDisplayZoom) ? roundedDisplayZoom : roundedDisplayZoom.toFixed(1)}×`;

  return (
    <div
      data-testid="track-trim-timeline"
      className="rounded-xl border border-line bg-surface-elevated/80 px-3 py-2.5"
    >
      {/* Top Control Row: Snap to Marks + Zoom Controls */}
      <div className="flex flex-wrap items-center justify-between gap-2 pb-2">
        <label
          title={t("recut.snapToMarksTooltip")}
          className="inline-flex cursor-pointer select-none items-center gap-1.5 text-[12px] font-medium text-ink"
        >
          <input
            type="checkbox"
            data-testid="checkbox-snap-marks"
            checked={snapEnabled}
            onChange={(e) => setSnapEnabled(e.target.checked)}
            className="h-3.5 w-3.5 rounded accent-indigo-600"
          />
          <span>{t("recut.snapToMarks")}</span>
          {manualMarks.length > 0 ? (
            <span
              data-testid="trim-manual-marks-count"
              className="inline-flex items-center gap-1 rounded-full bg-indigo-50 px-1.5 py-0.5 font-mono text-[10.5px] font-semibold text-indigo-700 ring-1 ring-inset ring-indigo-200"
            >
              <span className="h-1.5 w-1.5 rounded-full bg-indigo-500" />
              {manualMarks.length}
            </span>
          ) : null}
        </label>

        {/* Zoom Toolbar */}
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            data-testid="btn-trim-zoom-out"
            disabled={zoom <= minZoom + 0.001}
            onClick={() => applyZoomWithCenter(zoom / 1.25)}
            title={t("recut.zoomOut")}
            aria-label={t("recut.zoomOut")}
            className="inline-flex h-6 w-6 items-center justify-center rounded-md border border-line bg-white text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
          >
            <ZoomOut className="h-3.5 w-3.5" />
          </button>

          <input
            type="range"
            data-testid="slider-trim-zoom"
            min={minZoom}
            max={MAX_ZOOM}
            step={0.05}
            value={zoom}
            aria-label={t("recut.zoomIn")}
            onChange={(e) => applyZoomWithCenter(Number(e.target.value))}
            className="h-1.5 w-20 cursor-pointer accent-zinc-900 sm:w-24"
          />

          <button
            type="button"
            data-testid="btn-trim-zoom-in"
            disabled={zoom >= MAX_ZOOM - 0.001}
            onClick={() => applyZoomWithCenter(zoom * 1.25)}
            title={t("recut.zoomIn")}
            aria-label={t("recut.zoomIn")}
            className="inline-flex h-6 w-6 items-center justify-center rounded-md border border-line bg-white text-ink-secondary transition-colors hover:border-line-strong hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
          >
            <ZoomIn className="h-3.5 w-3.5" />
          </button>

          <span
            data-testid="trim-zoom-value"
            className="min-w-[40px] rounded-md border border-line bg-white px-1.5 py-0.5 text-center font-mono text-[11px] font-semibold tabular-nums text-ink-secondary"
          >
            {zoomLabel}
          </span>

          <div className="mx-0.5 h-3.5 w-px bg-line" />

          <button
            type="button"
            data-testid="btn-trim-zoom-fit"
            onClick={handleZoomFit}
            title={t("recut.zoomFitTooltip")}
            className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-white px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:bg-surface-muted hover:text-ink"
          >
            <Maximize2 className="h-3 w-3" />
            <span>{t("recut.zoomFit")}</span>
          </button>

          <button
            type="button"
            data-testid="btn-trim-zoom-reset"
            disabled={Math.abs(zoom - MIN_ZOOM) < 0.01 && !hasExtendedTail}
            onClick={handleZoomReset}
            title={t("recut.zoomResetTooltip")}
            className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-white px-2 text-[11px] font-medium text-ink-secondary transition-colors hover:border-line-strong hover:bg-surface-muted hover:text-ink disabled:cursor-not-allowed disabled:opacity-45"
          >
            <RotateCcw className="h-3 w-3" />
            <span>{t("recut.zoomReset")}</span>
          </button>
        </div>
      </div>

      {/* Scrollable Track Container with subtle left/right overflow shadow cues */}
      <div className="relative overflow-hidden rounded-lg border border-line bg-white">
        {canScrollLeft ? (
          <div className="pointer-events-none absolute inset-y-0 left-0 z-30 w-5 bg-gradient-to-r from-zinc-900/12 to-transparent" />
        ) : null}
        {canScrollRight ? (
          <div className="pointer-events-none absolute inset-y-0 right-0 z-30 w-5 bg-gradient-to-l from-zinc-900/12 to-transparent" />
        ) : null}

        <div
          ref={scrollContainerRef}
          data-testid="trim-scroll-container"
          onScroll={(e) => setScrollLeft(e.currentTarget.scrollLeft)}
          className="w-full overflow-x-auto overflow-y-hidden pb-2 pt-1.5"
        >
        <div
          className="relative select-none"
          style={{
            width: `${innerWidthPx}px`,
            paddingLeft: `${PADDING_X}px`,
            paddingRight: `${PADDING_X}px`,
          }}
        >
          {/* Coordinate Track Wrapper (aligned 1:1 across ruler, mark lane, and filmstrip) */}
          <div ref={trackAreaRef} className="relative" style={{ width: `${trackWidthPx}px` }}>
            {/* 1. Time Ruler */}
            <div className="relative h-5 border-b border-line/70">
              {rulerTicks.map((tick, idx) => {
                const isFirst = idx === 0;
                const isLast = tick.px >= trackWidthPx - 2;
                return (
                  <div
                    key={`${tick.ms}-${idx}`}
                    style={{ left: `${tick.px}px` }}
                    className="pointer-events-none absolute bottom-0 top-0"
                  >
                    <span
                      className={cn(
                        "absolute top-0 whitespace-nowrap font-mono text-[10px] leading-none tabular-nums text-ink-muted",
                        isFirst
                          ? "left-0"
                          : isLast
                            ? "right-0"
                            : "-translate-x-1/2"
                      )}
                    >
                      {tick.label}
                    </span>
                    <span className="absolute bottom-0 left-0 h-1.5 w-px bg-line-strong" />
                  </div>
                );
              })}
            </div>

            {/* 2. Upper Manual Mark Lane */}
            <div
              data-testid="trim-mark-lane"
              onMouseMove={handleMarkLaneMouseMove}
              onMouseLeave={() => setLaneHoverMs(null)}
              onClick={handleMarkLaneClick}
              className="relative h-7 cursor-crosshair"
            >
              {/* Hover '+' Add Mark Control */}
              {laneHoverMs !== null && hoveredMarkId === null && activeDrag === null ? (
                <>
                  <div
                    style={{ left: `${msToPx(laneHoverMs)}px` }}
                    className="pointer-events-none absolute bottom-[-64px] top-3.5 z-10 w-px -translate-x-1/2 bg-indigo-400/70"
                  />
                  <button
                    type="button"
                    data-testid="trim-hover-add-mark"
                    style={{
                      left: `${clamp(msToPx(laneHoverMs), 36, Math.max(36, trackWidthPx - 36))}px`,
                    }}
                    title={t("recut.hoverAddMarkTitle", {
                      time: formatDurationMs(laneHoverMs),
                    })}
                    onClick={(e) => {
                      e.stopPropagation();
                      void onAddMark(laneHoverMs);
                    }}
                    className="absolute bottom-1 z-20 inline-flex h-[18px] -translate-x-1/2 items-center gap-0.5 rounded-full bg-indigo-600 px-1.5 font-mono text-[10px] font-medium text-white shadow-sm ring-2 ring-white transition-transform hover:scale-105 hover:bg-indigo-700"
                  >
                    <Plus className="h-2.5 w-2.5 stroke-[3]" />
                    <span>{formatDurationMs(laneHoverMs)}</span>
                  </button>
                </>
              ) : null}

              {/* Existing Manual Marks */}
              {manualMarks.map((mark) => {
                const leftPx = msToPx(mark.ts_ms);
                const isHovered = hoveredMarkId === mark.id;
                const isSnapped = snappedMarkId === mark.id;
                return (
                  <div
                    key={mark.id}
                    data-testid="trim-mark-item"
                    data-mark-id={mark.id}
                    style={{ left: `${leftPx}px` }}
                    className={cn(
                      "absolute bottom-0 top-0 -translate-x-1/2",
                      isSnapped ? "z-30" : "z-20"
                    )}
                  >
                    {/* Vertical alignment stem crossing down through the filmstrip */}
                    <span
                      data-testid={isSnapped ? "trim-snap-guide" : undefined}
                      className={cn(
                        "pointer-events-none absolute left-1/2 top-4 -translate-x-1/2 transition-all",
                        isSnapped
                          ? "bottom-[-66px] z-30 w-[2px] bg-amber-400 shadow-[0_0_8px_rgba(251,191,36,0.95)]"
                          : isHovered
                            ? "bottom-[-64px] z-10 w-[1.5px] bg-red-400/80"
                            : "bottom-[-64px] z-10 w-[1.5px] bg-indigo-400/70"
                      )}
                    />

                    {/* Pin / Hover '-' Cancel Button */}
                    <button
                      type="button"
                      data-testid="trim-remove-mark"
                      data-mark-id={mark.id}
                      onMouseEnter={() => setHoveredMarkId(mark.id)}
                      onMouseLeave={() =>
                        setHoveredMarkId((prev) => (prev === mark.id ? null : prev))
                      }
                      onClick={(e) => {
                        e.stopPropagation();
                        setHoveredMarkId(null);
                        void onDeleteMark(mark);
                      }}
                      title={t("recut.markRemoveTitle", {
                        time: formatDurationMs(mark.ts_ms),
                      })}
                      aria-label={t("recut.markRemoveTitle", {
                        time: formatDurationMs(mark.ts_ms),
                      })}
                      className={cn(
                        "absolute bottom-1 left-1/2 flex h-[18px] w-[18px] -translate-x-1/2 items-center justify-center rounded-full shadow-sm ring-2 ring-white transition-all",
                        isHovered
                          ? "scale-110 bg-red-500 text-white"
                          : isSnapped
                            ? "scale-110 bg-amber-500 text-white ring-amber-200"
                            : "bg-indigo-500 text-white hover:bg-red-500"
                      )}
                    >
                      {isHovered ? (
                        <Minus className="h-2.5 w-2.5 stroke-[3]" />
                      ) : (
                        <Bookmark className="h-2.5 w-2.5 fill-current" />
                      )}
                    </button>
                  </div>
                );
              })}
            </div>

            {/* 3. iPhone-Style Filmstrip + Trim Frame */}
            <div className="relative h-[62px]">
              {/* Filmstrip background + scrubbable body */}
              <div
                data-testid="trim-filmstrip"
                onPointerDown={(e) => beginDrag("playhead", e)}
                onPointerMove={handleDragMove}
                onPointerUp={finishDrag}
                onPointerCancel={finishDrag}
                className="relative h-full w-full cursor-pointer overflow-hidden rounded-md bg-zinc-950 ring-1 ring-inset ring-zinc-900/20 touch-none"
              >
                {thumbs.length > 0 ? (
                  <div
                    className="flex h-full"
                    style={{
                      width:
                        isRecording && filmstripDurationMs > 0
                          ? `${clamp(Math.round(filmstripDurationMs * pxPerMs), 0, trackWidthPx)}px`
                          : "100%",
                    }}
                  >
                    {thumbs.map((thumb) => (
                      <FilmstripTile key={thumb.index} url={thumb.url} />
                    ))}
                  </div>
                ) : (
                  <div
                    className={cn(
                      "flex h-full w-full items-center",
                      filmstripLoading
                        ? "animate-pulse bg-gradient-to-r from-zinc-900 via-zinc-800 to-zinc-900"
                        : "bg-zinc-900"
                    )}
                  />
                )}

                {/* Subtle live recording trailing edge indicator on the far right */}
                {isRecording ? (
                  <div className="pointer-events-none absolute inset-y-0 right-0 w-[2px] bg-red-500/80 shadow-[0_0_6px_rgba(239,68,68,0.85)]" />
                ) : null}

                {/* Dimmed overlays outside [startMs, endMs] */}
                {startPx > 0 ? (
                  <div
                    style={{ left: 0, width: `${startPx}px` }}
                    className="pointer-events-none absolute inset-y-0 bg-black/60"
                  />
                ) : null}
                {endPx < trackWidthPx ? (
                  <div
                    style={{
                      left: `${endPx}px`,
                      width: `${Math.max(0, trackWidthPx - endPx)}px`,
                    }}
                    className="pointer-events-none absolute inset-y-0 bg-black/60"
                  />
                ) : null}

                {/* Selected window top & bottom golden frame bars */}
                <div
                  data-testid="trim-selection-window"
                  style={{
                    left: `${startPx}px`,
                    width: `${Math.max(0, endPx - startPx)}px`,
                  }}
                  className="pointer-events-none absolute inset-y-0 border-y-[3px] border-amber-400"
                />
              </div>

              {/* Left Trim Handle (outer-aligned so handles never overlap even on tiny clips) */}
              <div
                role="slider"
                tabIndex={0}
                data-testid="trim-handle-start"
                aria-label={t("recut.dragHandleStart")}
                aria-valuemin={0}
                aria-valuemax={Math.max(0, endMs - minDurationMs)}
                aria-valuenow={startMs}
                title={t("recut.dragHandleStart")}
                style={{
                  left: `${startPx - HANDLE_WIDTH}px`,
                  width: `${HANDLE_WIDTH}px`,
                }}
                onPointerDown={(e) => beginDrag("start", e)}
                onPointerMove={handleDragMove}
                onPointerUp={finishDrag}
                onPointerCancel={finishDrag}
                onKeyDown={(e) => handleHandleKeyDown("start", e)}
                className={cn(
                  "absolute inset-y-0 z-20 flex cursor-ew-resize items-center justify-center rounded-l-md bg-amber-400 shadow-md transition-colors hover:bg-amber-300 focus:outline-none focus-visible:ring-2 focus-visible:ring-amber-600 touch-none",
                  activeDrag === "start" && "bg-amber-300 ring-2 ring-amber-200/80"
                )}
              >
                <span className="h-6 w-[2.5px] rounded-full bg-white shadow-sm" />
              </div>

              {/* Right Trim Handle */}
              <div
                role="slider"
                tabIndex={0}
                data-testid="trim-handle-end"
                aria-label={t("recut.dragHandleEnd")}
                aria-valuemin={Math.min(safeTotalMs, startMs + minDurationMs)}
                aria-valuemax={safeTotalMs}
                aria-valuenow={endMs}
                title={t("recut.dragHandleEnd")}
                style={{
                  left: `${endPx}px`,
                  width: `${HANDLE_WIDTH}px`,
                }}
                onPointerDown={(e) => beginDrag("end", e)}
                onPointerMove={handleDragMove}
                onPointerUp={finishDrag}
                onPointerCancel={finishDrag}
                onKeyDown={(e) => handleHandleKeyDown("end", e)}
                className={cn(
                  "absolute inset-y-0 z-20 flex cursor-ew-resize items-center justify-center rounded-r-md bg-amber-400 shadow-md transition-colors hover:bg-amber-300 focus:outline-none focus-visible:ring-2 focus-visible:ring-amber-600 touch-none",
                  activeDrag === "end" && "bg-amber-300 ring-2 ring-amber-200/80"
                )}
              >
                <span className="h-6 w-[2.5px] rounded-full bg-white shadow-sm" />
              </div>

              {/* Playhead Scrubber */}
              <div
                data-testid="trim-playhead"
                style={{ left: `${playheadPx}px` }}
                onPointerDown={(e) => beginDrag("playhead", e)}
                onPointerMove={handleDragMove}
                onPointerUp={finishDrag}
                onPointerCancel={finishDrag}
                className="absolute inset-y-0 z-30 -ml-1.5 flex w-3 cursor-ew-resize justify-center touch-none"
              >
                <span className="pointer-events-none absolute -top-1.5 h-3 w-2.5 rounded-full bg-white shadow ring-1 ring-zinc-900/35" />
                <span className="pointer-events-none h-full w-[2px] bg-white shadow-[0_0_4px_rgba(0,0,0,0.85)]" />
              </div>

              {/* Floating Dark Timecode Tooltip while Dragging */}
              {activeDrag !== null ? (
                <div
                  data-testid="trim-drag-tooltip"
                  style={{ left: `${clampedTooltipPx}px` }}
                  className="pointer-events-none absolute bottom-full z-40 mb-1.5 flex -translate-x-1/2 items-center gap-1.5 whitespace-nowrap rounded-md bg-zinc-900/95 px-2 py-0.5 font-mono text-[11px] font-medium tabular-nums text-white shadow-lg ring-1 ring-white/15"
                >
                  {snappedMarkId ? (
                    <span
                      data-testid="trim-tooltip-snapped-dot"
                      className="h-1.5 w-1.5 rounded-full bg-amber-400 ring-2 ring-amber-400/40"
                    />
                  ) : null}
                  <span>{formatTimecodeTenths(activeTooltipMs)}</span>
                </div>
              ) : null}
            </div>
          </div>
        </div>
        </div>
      </div>
    </div>
  );
}
