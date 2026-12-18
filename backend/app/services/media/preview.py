"""Whole-track preview MP4 caching, filmstrip thumbnail generation, and fast frame extraction."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.config import strip_proxy_env
from app.core.paths import detect_ffmpeg
from app.services.media.slicer import RawPartSliceInput, SliceError, export_master_mp4

log = logging.getLogger("preview_media")

PREVIEW_CACHE_DIR_NAME = ".preview_cache"
FILMSTRIP_DIR_NAME = "filmstrip"
FILMSTRIP_META_NAME = "meta.json"
PREVIEW_MP4_NAME = "preview_master.mp4"
PREVIEW_META_NAME = "preview_meta.json"
_JPEG_SOI = b"\xff\xd8"


class PreviewMediaError(RuntimeError):
    """Raised when preview video, filmstrip, or frame extraction fails."""


def _valid_ordered_parts(parts: Sequence[RawPartSliceInput]) -> list[RawPartSliceInput]:
    """Return existing non-empty parts sorted by logical timeline order."""
    ordered = sorted(parts, key=lambda p: (p.logical_start_ms, p.part_index))
    valid: list[RawPartSliceInput] = []
    for part in ordered:
        try:
            st = part.file_path.stat()
        except OSError:
            continue
        if part.file_path.is_file() and st.st_size > 0:
            valid.append(part)
    return valid


def _compute_parts_sig(parts: Sequence[RawPartSliceInput]) -> list[list[int | str]]:
    """Build a JSON-serializable signature reflecting part identity, size, and mtime."""
    sig: list[list[int | str]] = []
    for part in sorted(parts, key=lambda p: (p.part_index, p.logical_start_ms)):
        try:
            st = part.file_path.stat()
        except OSError:
            continue
        sig.append(
            [int(part.part_index), part.file_path.name, int(st.st_size), int(st.st_mtime_ns)]
        )
    return sig


def _map_ts_to_part(
    ts_ms: int,
    parts: Sequence[RawPartSliceInput],
) -> tuple[RawPartSliceInput, int] | None:
    """Map logical ``ts_ms`` to ``(part, local_offset_ms)``, clamping gaps/out-of-range bounds."""
    if not parts:
        return None

    ordered = sorted(parts, key=lambda p: (p.logical_start_ms, p.part_index))
    target = max(0, int(ts_ms))

    for part in ordered:
        p_start = max(0, int(part.logical_start_ms))
        p_end = max(p_start, int(part.logical_end_ms))
        if p_start <= target <= p_end:
            return (part, target - p_start)

    first = ordered[0]
    first_start = max(0, int(first.logical_start_ms))
    if target < first_start:
        return (first, 0)

    last = ordered[-1]
    last_start = max(0, int(last.logical_start_ms))
    last_end = max(last_start, int(last.logical_end_ms))
    if target > last_end:
        return (last, max(0, last_end - last_start))

    # Target lies in a recording gap between two consecutive parts; snap to the nearer boundary.
    for idx in range(len(ordered) - 1):
        prev = ordered[idx]
        curr = ordered[idx + 1]
        prev_start = max(0, int(prev.logical_start_ms))
        prev_end = max(prev_start, int(prev.logical_end_ms))
        curr_start = max(0, int(curr.logical_start_ms))
        if prev_end < target < curr_start:
            if target - prev_end <= curr_start - target:
                return (prev, max(0, prev_end - prev_start))
            return (curr, 0)

    return (last, max(0, last_end - last_start))


async def _reap_process(proc: asyncio.subprocess.Process, *, grace_sec: float = 0.5) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_sec)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()


def _write_bytes_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_bytes(payload)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    _write_bytes_atomic(path, encoded)


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def _run_frame_ffmpeg(
    ffmpeg_bin: Path | str,
    input_path: Path,
    *,
    seek_ms: int,
    max_width: int,
    timeout_sec: float,
) -> tuple[int, bytes, str]:
    seek_sec = max(0.0, seek_ms / 1000.0)
    cmd = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-ss",
        f"{seek_sec:.3f}",
        "-i",
        str(input_path),
        "-frames:v",
        "1",
        "-vf",
        f"scale='min({max_width},iw)':-2",
        "-q:v",
        "5",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=strip_proxy_env(),
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(), timeout=timeout_sec
        )
    except TimeoutError as exc:
        await _reap_process(proc)
        raise PreviewMediaError("提取视频帧超时，请稍后重试") from exc
    except BaseException:
        await _reap_process(proc)
        raise

    rc = proc.returncode if proc.returncode is not None else -1
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    return rc, stdout_bytes, stderr_text


async def extract_frame_jpeg(
    *,
    parts: Sequence[RawPartSliceInput],
    ts_ms: int,
    max_width: int = 640,
    ffmpeg_path: Path | None = None,
    timeout_sec: float = 10.0,
) -> bytes:
    """Extract a single JPEG frame at logical ``ts_ms`` using fast FFmpeg input seek."""
    ffmpeg_bin = ffmpeg_path or detect_ffmpeg()
    if ffmpeg_bin is None:
        raise PreviewMediaError("视频处理组件缺失，请重新安装 LiveCut")

    valid_parts = _valid_ordered_parts(parts)
    mapped = _map_ts_to_part(ts_ms, valid_parts)
    if mapped is None:
        raise PreviewMediaError("未找到可用的视频文件，无法提取预览帧")

    part, local_ms = mapped
    safe_width = max(32, min(1920, int(max_width)))
    effective_timeout = max(1.0, float(timeout_sec))

    candidates: list[int] = [local_ms]
    if local_ms > 500:
        candidates.append(local_ms - 500)
    if local_ms > 0:
        candidates.append(0)

    last_err = ""
    for seek_ms in candidates:
        rc, jpeg_bytes, err = await _run_frame_ffmpeg(
            ffmpeg_bin,
            part.file_path,
            seek_ms=seek_ms,
            max_width=safe_width,
            timeout_sec=effective_timeout,
        )
        if rc == 0 and len(jpeg_bytes) >= 2 and jpeg_bytes[:2] == _JPEG_SOI:
            return jpeg_bytes
        last_err = err or f"rc={rc}, bytes={len(jpeg_bytes)}"
        log.debug(
            "Frame extraction at seek_ms=%d for %s yielded empty/error (%s)",
            seek_ms,
            part.file_path.name,
            last_err,
        )

    log.warning(
        "Failed extracting preview frame for %s at ts_ms=%d: %s",
        part.file_path,
        ts_ms,
        last_err,
    )
    raise PreviewMediaError("无法提取视频帧画面")


def _compute_filmstrip_timestamps(duration_ms: int, count: int) -> list[int]:
    safe_count = max(1, int(count))
    if safe_count == 1:
        return [0]
    max_ts = max(0, int(duration_ms) - 100)
    return [int(round(idx * max_ts / (safe_count - 1))) for idx in range(safe_count)]


def _read_cached_filmstrip(
    cache_dir: Path,
    *,
    count: int,
    thumb_width: int,
    parts_sig: list[list[int | str]],
) -> list[tuple[int, int, str]] | None:
    meta = _read_json_dict(cache_dir / FILMSTRIP_META_NAME)
    if meta is None:
        return None
    if meta.get("count") != count or meta.get("parts_sig") != parts_sig:
        return None
    if "thumb_width" in meta and meta.get("thumb_width") != thumb_width:
        return None
    raw_thumbs = meta.get("thumbs")
    if not isinstance(raw_thumbs, list) or len(raw_thumbs) != count:
        return None

    result: list[tuple[int, int, str]] = []
    for item in raw_thumbs:
        if not isinstance(item, dict):
            return None
        idx = item.get("index")
        ts = item.get("ts_ms")
        fname = item.get("file_name")
        if not isinstance(idx, int) or not isinstance(ts, int) or not isinstance(fname, str):
            return None
        if not fname or "/" in fname or "\\" in fname or ".." in fname:
            return None
        fpath = cache_dir / fname
        try:
            if not fpath.is_file() or fpath.stat().st_size <= 0:
                return None
        except OSError:
            return None
        result.append((idx, ts, fname))
    return result


async def generate_filmstrip(
    *,
    session_dir: Path,
    parts: Sequence[RawPartSliceInput],
    duration_ms: int,
    count: int = 16,
    thumb_width: int = 160,
    ffmpeg_path: Path | None = None,
) -> list[tuple[int, int, str]]:
    """Generate (or reuse cached) evenly spaced timeline filmstrip JPEG thumbnails."""
    ffmpeg_bin = ffmpeg_path or detect_ffmpeg()
    if ffmpeg_bin is None:
        raise PreviewMediaError("视频处理组件缺失，请重新安装 LiveCut")

    valid_parts = _valid_ordered_parts(parts)
    if not valid_parts:
        raise PreviewMediaError("未找到可用的视频文件，无法生成时间轴缩略图")

    safe_count = max(1, min(64, int(count)))
    safe_width = max(32, min(640, int(thumb_width)))
    effective_duration = max(0, int(duration_ms))
    if effective_duration == 0:
        effective_duration = max(0, max(p.logical_end_ms for p in valid_parts))

    parts_sig = _compute_parts_sig(valid_parts)
    cache_dir = session_dir / PREVIEW_CACHE_DIR_NAME / FILMSTRIP_DIR_NAME

    cached = await asyncio.to_thread(
        _read_cached_filmstrip,
        cache_dir,
        count=safe_count,
        thumb_width=safe_width,
        parts_sig=parts_sig,
    )
    if cached is not None:
        return cached

    timestamps = _compute_filmstrip_timestamps(effective_duration, safe_count)
    await asyncio.to_thread(cache_dir.mkdir, parents=True, exist_ok=True)

    sem = asyncio.Semaphore(4)

    async def _extract_one(idx: int, ts_ms: int) -> tuple[int, int, str]:
        file_name = f"thumb_{idx:03d}.jpg"
        async with sem:
            jpeg_bytes = await extract_frame_jpeg(
                parts=valid_parts,
                ts_ms=ts_ms,
                max_width=safe_width,
                ffmpeg_path=ffmpeg_bin,
                timeout_sec=10.0,
            )
        await asyncio.to_thread(_write_bytes_atomic, cache_dir / file_name, jpeg_bytes)
        return (idx, ts_ms, file_name)

    extracted = list(
        await asyncio.gather(
            *(_extract_one(idx, ts_ms) for idx, ts_ms in enumerate(timestamps))
        )
    )
    extracted.sort(key=lambda item: item[0])

    expected_names = {fname for _, _, fname in extracted}

    def _finalize_cache() -> None:
        for entry in cache_dir.iterdir():
            if not entry.is_file():
                continue
            is_stale_thumb = (
                entry.name.startswith("thumb_")
                and entry.name.endswith(".jpg")
                and entry.name not in expected_names
            )
            is_temp_thumb = entry.name.startswith(".thumb_") and entry.name.endswith(".tmp")
            if is_stale_thumb or is_temp_thumb:
                with contextlib.suppress(OSError):
                    entry.unlink()

        meta_payload: dict[str, Any] = {
            "duration_ms": effective_duration,
            "count": safe_count,
            "thumb_width": safe_width,
            "parts_sig": parts_sig,
            "thumbs": [
                {"index": idx, "ts_ms": ts_ms, "file_name": fname}
                for idx, ts_ms, fname in extracted
            ],
        }
        _write_json_atomic(cache_dir / FILMSTRIP_META_NAME, meta_payload)

    await asyncio.to_thread(_finalize_cache)
    return extracted


async def ensure_preview_mp4(
    *,
    session_dir: Path,
    parts: Sequence[RawPartSliceInput],
    video_codec: str,
    temp_tag: str,
    ffmpeg_path: Path | None = None,
) -> Path:
    """Losslessly remux/concat raw parts into a cached ``preview_master.mp4``."""
    valid_parts = _valid_ordered_parts(parts)
    if not valid_parts:
        raise PreviewMediaError("未找到可用的原始录制文件，无法生成预览视频")

    parts_sig = _compute_parts_sig(valid_parts)
    cache_root = session_dir / PREVIEW_CACHE_DIR_NAME
    cache_mp4 = cache_root / PREVIEW_MP4_NAME
    meta_path = cache_root / PREVIEW_META_NAME

    def _is_cache_fresh() -> bool:
        try:
            if not cache_mp4.is_file() or cache_mp4.stat().st_size <= 0:
                return False
        except OSError:
            return False
        meta = _read_json_dict(meta_path)
        return meta is not None and meta.get("parts_sig") == parts_sig

    if await asyncio.to_thread(_is_cache_fresh):
        return cache_mp4

    await asyncio.to_thread(cache_root.mkdir, parents=True, exist_ok=True)
    try:
        await export_master_mp4(
            parts=valid_parts,
            output_mp4_path=cache_mp4,
            video_codec=video_codec,
            temp_tag=f"prev_{temp_tag}",
            ffmpeg_path=ffmpeg_path,
        )
    except SliceError as exc:
        raise PreviewMediaError(str(exc)) from exc

    await asyncio.to_thread(
        _write_json_atomic,
        meta_path,
        {"parts_sig": parts_sig, "video_codec": video_codec},
    )
    return cache_mp4
