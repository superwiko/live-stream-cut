import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]): string {
  return twMerge(clsx(inputs));
}

/** Format milliseconds into HH:MM:SS (clamped >= 0). */
export function formatDurationMs(ms: number): string {
  const safeMs = Number.isFinite(ms) ? Math.max(0, Math.floor(ms)) : 0;
  const totalSec = Math.floor(safeMs / 1000);
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const seconds = totalSec % 60;
  return [hours, minutes, seconds].map((n) => String(n).padStart(2, "0")).join(":");
}

/** Format milliseconds into HH:MM:SS.d with stable 0.1s precision. */
export function formatTimecodeTenths(ms: number): string {
  const safeMs = Number.isFinite(ms) ? Math.max(0, Math.round(ms)) : 0;
  const totalTenths = Math.floor(safeMs / 100);
  const tenths = totalTenths % 10;
  const totalSec = Math.floor(totalTenths / 10);
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const seconds = totalSec % 60;
  const hhmmss = [hours, minutes, seconds].map((n) => String(n).padStart(2, "0")).join(":");
  return `${hhmmss}.${tenths}`;
}

/** Format duration milliseconds into MM:SS.d (or HH:MM:SS.d when >= 1 hour). */
export function formatShortDurationTenths(ms: number): string {
  const safeMs = Number.isFinite(ms) ? Math.max(0, Math.round(ms)) : 0;
  const totalTenths = Math.floor(safeMs / 100);
  const tenths = totalTenths % 10;
  const totalSec = Math.floor(totalTenths / 10);
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const seconds = totalSec % 60;
  if (hours > 0) {
    return `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}.${tenths}`;
  }
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}.${tenths}`;
}

/** Format timeline ruler tick cleanly (MM:SS or HH:MM:SS). */
export function formatRulerTickMs(ms: number, showHours: boolean): string {
  const safeMs = Number.isFinite(ms) ? Math.max(0, Math.round(ms)) : 0;
  const totalSec = Math.floor(safeMs / 1000);
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const seconds = totalSec % 60;
  if (showHours || hours > 0) {
    return [hours, minutes, seconds].map((n) => String(n).padStart(2, "0")).join(":");
  }
  return [minutes, seconds].map((n) => String(n).padStart(2, "0")).join(":");
}

/** Format bits-per-second into human-readable Mbps / kbps. */
export function formatBitrate(bps: number): string {
  if (!Number.isFinite(bps) || bps <= 0) return "0 kbps";
  if (bps >= 1_000_000) {
    return `${(bps / 1_000_000).toFixed(2)} Mbps`;
  }
  return `${Math.round(bps / 1_000)} kbps`;
}

/** Format byte count into B / KB / MB / GB / TB. */
export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  const decimals = unitIndex === 0 ? 0 : value >= 100 ? 1 : 2;
  return `${value.toFixed(decimals)} ${units[unitIndex]}`;
}

const shanghaiDateTimeFmt = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

const shanghaiDateTimeSecFmt = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

/** Format UTC ISO-8601 timestamp into Asia/Shanghai local time string. */
export function formatShanghaiTime(
  iso: string | null | undefined,
  options?: { withSeconds?: boolean }
): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const fmt = options?.withSeconds ? shanghaiDateTimeSecFmt : shanghaiDateTimeFmt;
  return fmt.format(date).replace(/\//g, "-");
}

/** Format frame rate cleanly (e.g. 60, 29.97). */
export function formatFps(fps: number): string {
  if (!Number.isFinite(fps) || fps <= 0) return "—";
  const rounded = Math.round(fps);
  if (Math.abs(fps - rounded) < 0.05) return `${rounded}fps`;
  return `${fps.toFixed(1)}fps`;
}
