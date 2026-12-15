"""Asynchronous lossless clip slicer with keyframe snapping, HEVC hvc1 tagging, and thumbnails.

Supports single-part copy slicing, multi-part cross-gap lossless concat, atomic ``.tmp.mp4``
replacement, ``+faststart`` moov placement, and thumbnail extraction with ``-ss 0`` fallback
(SPEC 4.3).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform
import re
import shutil
import uuid
from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

from app.config import strip_proxy_env
from app.core.clock import Clock, get_clock
from app.core.paths import detect_ffmpeg
from app.repositories import clips_repo
from app.schemas.models import ClipModel, SliceMode

log = logging.getLogger("clip_slicer")

HEVC_CODECS = frozenset({"hevc", "h265", "hvc1", "hev1"})
_ENCODER_LINE_RE = re.compile(r"^\s*[VAS\.][F\.][S\.][X\.][B\.][D\.]\s+([a-zA-Z0-9_]+)\s+")
_AVAILABLE_ENCODERS_CACHE: dict[str, frozenset[str]] = {}
DEFAULT_SMART_CUT_BITRATE_KBPS = 6000


class SliceError(RuntimeError):
    """Base error raised when a clip cannot be mapped or exported."""


class SliceMappingError(SliceError):
    """Raised when a requested logical interval does not overlap any master raw part."""


@dataclass(frozen=True)
class RawPartSliceInput:
    """Physical master FLV segment descriptor used for interval-to-part mapping."""

    part_index: int
    file_path: Path
    logical_start_ms: int
    logical_end_ms: int
    keyframes_ms: tuple[int, ...] = ()


@dataclass(frozen=True)
class PartSegment:
    """One physical segment slice aligned to its preceding keyframe."""

    part_index: int
    file_path: Path
    logical_start_ms: int
    part_ss_ms: int
    part_to_ms: int
    kf_ss_ms: int

    @property
    def duration_ms(self) -> int:
        return max(100, self.part_to_ms - self.kf_ss_ms)


@dataclass(frozen=True)
class MappedSlice:
    """Resolved mapping from a logical ``[start_ms, end_ms]`` interval to 1+ master segments."""

    segments: tuple[PartSegment, ...]
    actual_start_ms: int
    actual_end_ms: int
    has_gap: bool
    gap_ms: int


@dataclass(frozen=True)
class ExportResult:
    """Files and actual bounds produced by a completed FFmpeg export."""

    mp4_path: Path
    thumb_path: Path | None
    size_bytes: int
    actual_start_ms: int
    actual_end_ms: int
    has_gap: bool
    gap_ms: int


@dataclass(frozen=True)
class SliceJob:
    """Queued asynchronous clip export request."""

    clip_id: str
    session_id: str
    start_ms: int
    end_ms: int
    parts: tuple[RawPartSliceInput, ...]
    output_mp4_path: Path
    video_codec: str
    mode: SliceMode = "copy"
    bitrate_bps: int = 0


ClipUpdatedCallback = Callable[[ClipModel], Awaitable[None]]


def is_hevc_codec(video_codec: str) -> bool:
    """Return True when the source stream uses HEVC / H.265 and requires ``-tag:v hvc1``."""
    return video_codec.strip().lower() in HEVC_CODECS


def snap_to_keyframe(part_ss_ms: int, keyframes_ms: Sequence[int]) -> int:
    """Return the largest keyframe timestamp ``<= part_ss_ms`` (fallback ``0``)."""
    if part_ss_ms <= 0 or not keyframes_ms:
        return 0
    best = 0
    for kf in keyframes_ms:
        if 0 <= kf <= part_ss_ms and kf > best:
            best = int(kf)
    return best


def map_interval_to_parts(
    start_ms: int,
    end_ms: int,
    parts: Sequence[RawPartSliceInput],
) -> MappedSlice:
    """Map a logical interval ``[start_ms, end_ms]`` onto one or more physical ``raw_part``s."""
    req_start = max(0, int(start_ms))
    req_end = max(0, int(end_ms))
    if req_end <= req_start:
        raise SliceMappingError("切片起止时间无效，请重新调整")

    ordered = sorted(parts, key=lambda p: (p.logical_start_ms, p.part_index))
    segments: list[PartSegment] = []

    for part in ordered:
        p_start = max(0, int(part.logical_start_ms))
        p_end = max(p_start, int(part.logical_end_ms))
        if p_end <= req_start or p_start >= req_end:
            continue
        overlap_start = max(req_start, p_start)
        overlap_end = min(req_end, p_end)
        if overlap_end <= overlap_start:
            continue
        part_ss_ms = overlap_start - p_start
        part_to_ms = overlap_end - p_start
        kf_ss_ms = snap_to_keyframe(part_ss_ms, part.keyframes_ms)
        segments.append(
            PartSegment(
                part_index=part.part_index,
                file_path=part.file_path,
                logical_start_ms=p_start,
                part_ss_ms=part_ss_ms,
                part_to_ms=part_to_ms,
                kf_ss_ms=kf_ss_ms,
            )
        )

    if not segments:
        raise SliceMappingError("这段时间里没有录到有效画面，请调整起止时间后重试")

    gap_ms = 0
    first_overlap_logical = segments[0].logical_start_ms + segments[0].part_ss_ms
    if first_overlap_logical > req_start:
        gap_ms += first_overlap_logical - req_start

    for idx in range(1, len(segments)):
        prev = segments[idx - 1]
        curr = segments[idx]
        prev_end_logical = prev.logical_start_ms + prev.part_to_ms
        curr_start_logical = curr.logical_start_ms + curr.part_ss_ms
        if curr_start_logical > prev_end_logical:
            gap_ms += curr_start_logical - prev_end_logical

    actual_start_ms = segments[0].logical_start_ms + segments[0].kf_ss_ms
    actual_end_ms = segments[-1].logical_start_ms + segments[-1].part_to_ms

    return MappedSlice(
        segments=tuple(segments),
        actual_start_ms=actual_start_ms,
        actual_end_ms=actual_end_ms,
        has_gap=gap_ms > 0,
        gap_ms=gap_ms,
    )


def build_single_copy_command(
    ffmpeg_bin: Path | str,
    segment: PartSegment,
    output_path: Path,
    *,
    video_codec: str,
    faststart: bool = True,
) -> list[str]:
    """Build lossless copy FFmpeg command using input ``-ss`` + ``-t`` (avoiding ``-to`` shift)."""
    kf_ss_sec = max(0.0, segment.kf_ss_ms / 1000.0)
    duration_sec = max(0.1, (segment.part_to_ms - segment.kf_ss_ms) / 1000.0)

    cmd: list[str] = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-ss",
        f"{kf_ss_sec:.3f}",
        "-i",
        str(segment.file_path),
        "-t",
        f"{duration_sec:.3f}",
        "-map",
        "0:v?",
        "-map",
        "0:a?",
        "-c",
        "copy",
    ]
    if is_hevc_codec(video_codec):
        cmd.extend(["-tag:v", "hvc1"])
    cmd.extend(["-avoid_negative_ts", "make_zero"])
    if faststart:
        cmd.extend(["-movflags", "+faststart"])
    cmd.extend(["-y", str(output_path)])
    return cmd


def clear_encoder_cache() -> None:
    """Clear the cached ``ffmpeg -encoders`` probe results."""
    _AVAILABLE_ENCODERS_CACHE.clear()


async def detect_available_encoders(ffmpeg_bin: Path | str) -> frozenset[str]:
    """Probe and cache available FFmpeg encoder names (e.g. ``hevc_videotoolbox``)."""
    cache_key = str(ffmpeg_bin)
    cached = _AVAILABLE_ENCODERS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    proc = await asyncio.create_subprocess_exec(
        str(ffmpeg_bin),
        "-hide_banner",
        "-encoders",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=strip_proxy_env(),
    )
    try:
        stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except TimeoutError:
        await _reap_process(proc)
        return frozenset()
    except BaseException:
        await _reap_process(proc)
        raise

    if proc.returncode != 0:
        return frozenset()

    found: set[str] = set()
    for line in stdout_b.decode("utf-8", errors="replace").splitlines():
        m = _ENCODER_LINE_RE.match(line)
        if m:
            found.add(m.group(1))
    result = frozenset(found)
    _AVAILABLE_ENCODERS_CACHE[cache_key] = result
    return result


def select_smart_cut_video_encoder(
    video_codec: str,
    available_encoders: AbstractSet[str] | None = None,
    *,
    prefer_hardware: bool = True,
) -> str:
    """Choose VideoToolbox hardware encoder on macOS with graceful libx265/libx264 fallback."""
    hevc = is_hevc_codec(video_codec)
    hw_enc = "hevc_videotoolbox" if hevc else "h264_videotoolbox"
    sw_enc = "libx265" if hevc else "libx264"
    is_darwin = platform.system() == "Darwin"

    if available_encoders is None:
        return hw_enc if (prefer_hardware and is_darwin) else sw_enc

    if prefer_hardware and is_darwin and hw_enc in available_encoders:
        return hw_enc
    if sw_enc in available_encoders:
        return sw_enc
    if hw_enc in available_encoders:
        return hw_enc
    return sw_enc


def _smart_cut_bitrate_arg(bitrate_bps: int) -> str:
    if bitrate_bps > 0:
        kbps = max(1500, min(30_000, int(round(bitrate_bps / 1000.0))))
        return f"{kbps}k"
    return f"{DEFAULT_SMART_CUT_BITRATE_KBPS}k"


def compute_slice_timeout_sec(
    clip_duration_sec: float,
    *,
    mode: SliceMode,
    base_timeout_sec: float = 120.0,
    is_software_fallback: bool = False,
) -> float:
    """Compute FFmpeg timeout budget, scaling with clip duration for ``smart_cut`` re-encoding."""
    base = max(5.0, float(base_timeout_sec))
    if mode != "smart_cut":
        return base
    dur = max(0.0, float(clip_duration_sec))
    scaled = max(base, min(1800.0, dur * 4.0 + 60.0))
    if is_software_fallback:
        return min(2400.0, max(scaled, dur * 6.0 + 60.0))
    return scaled


def build_single_smart_cut_command(
    ffmpeg_bin: Path | str,
    segment: PartSegment,
    output_path: Path,
    *,
    video_codec: str,
    video_encoder: str | None = None,
    bitrate_bps: int = 0,
    faststart: bool = True,
) -> list[str]:
    """Build frame-accurate ``smart_cut`` FFmpeg command for ``[part_ss_ms, part_to_ms]``."""
    part_ss_sec = max(0.0, segment.part_ss_ms / 1000.0)
    duration_sec = max(0.05, (segment.part_to_ms - segment.part_ss_ms) / 1000.0)
    encoder = video_encoder or select_smart_cut_video_encoder(video_codec)
    bitrate_str = _smart_cut_bitrate_arg(bitrate_bps)

    cmd: list[str] = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-ss",
        f"{part_ss_sec:.3f}",
        "-i",
        str(segment.file_path),
        "-t",
        f"{duration_sec:.3f}",
        "-map",
        "0:v?",
        "-map",
        "0:a?",
        "-c:v",
        encoder,
        "-b:v",
        bitrate_str,
    ]
    if encoder in ("libx264", "libx265"):
        cmd.extend(["-preset", "fast"])
    cmd.extend(["-pix_fmt", "yuv420p"])
    if is_hevc_codec(video_codec):
        cmd.extend(["-tag:v", "hvc1"])
    cmd.extend(
        [
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-avoid_negative_ts",
            "make_zero",
        ]
    )
    if faststart:
        cmd.extend(["-movflags", "+faststart"])
    cmd.extend(["-y", str(output_path)])
    return cmd


def build_concat_copy_command(
    ffmpeg_bin: Path | str,
    list_file: Path,
    output_path: Path,
    *,
    video_codec: str,
) -> list[str]:
    """Build lossless FFmpeg concat demuxer command for cross-gap multi-part slices."""
    cmd: list[str] = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_file),
        "-map",
        "0:v?",
        "-map",
        "0:a?",
        "-c",
        "copy",
    ]
    if is_hevc_codec(video_codec):
        cmd.extend(["-tag:v", "hvc1"])
    cmd.extend(["-movflags", "+faststart", "-y", str(output_path)])
    return cmd


def build_master_single_copy_command(
    ffmpeg_bin: Path | str,
    part_path: Path,
    output_path: Path,
    *,
    video_codec: str,
) -> list[str]:
    """Build lossless single-part FLV -> MP4 remux command for full-session master export."""
    cmd: list[str] = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(part_path),
        "-map",
        "0:v?",
        "-map",
        "0:a?",
        "-c",
        "copy",
    ]
    if is_hevc_codec(video_codec):
        cmd.extend(["-tag:v", "hvc1"])
    cmd.extend(["-movflags", "+faststart", "-y", str(output_path)])
    return cmd


def _escape_concat_path(path: Path) -> str:
    return str(path.resolve()).replace("'", "'\\''")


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


async def _run_ffmpeg(cmd: Sequence[str], *, timeout_sec: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=strip_proxy_env(),
    )
    try:
        _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except TimeoutError as exc:
        await _reap_process(proc)
        log.warning("FFmpeg slice command timed out after %.0fs", timeout_sec)
        raise SliceError("视频处理超时，请稍后重试") from exc
    except BaseException:
        await _reap_process(proc)
        raise

    rc = proc.returncode if proc.returncode is not None else -1
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    return rc, stderr_text


async def generate_thumbnail(
    ffmpeg_bin: Path | str,
    mp4_path: Path,
    thumb_path: Path,
    *,
    timeout_sec: float = 15.0,
) -> Path | None:
    """Extract a JPEG thumbnail at 0.2 s, falling back to 0 s if the clip is very short."""
    tmp_thumb = thumb_path.with_name(f".{thumb_path.stem}.{uuid.uuid4().hex[:8]}.tmp.jpg")
    for seek_sec in ("0.2", "0"):
        with contextlib.suppress(OSError):
            tmp_thumb.unlink()
        cmd = [
            str(ffmpeg_bin),
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-ss",
            seek_sec,
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            "-q:v",
            "4",
            "-y",
            str(tmp_thumb),
        ]
        try:
            rc, err = await _run_ffmpeg(cmd, timeout_sec=timeout_sec)
        except SliceError as exc:
            log.warning(
                "Thumbnail extraction timed out at ss=%s for %s: %s",
                seek_sec,
                mp4_path,
                exc,
            )
            continue
        if rc == 0 and tmp_thumb.is_file() and tmp_thumb.stat().st_size > 0:
            os.replace(tmp_thumb, thumb_path)
            return thumb_path
        log.debug("Thumbnail attempt ss=%s failed (rc=%s): %s", seek_sec, rc, err)

    with contextlib.suppress(OSError):
        tmp_thumb.unlink()
    return None


async def _export_single_segment(
    ffmpeg_bin: Path | str,
    segment: PartSegment,
    output_path: Path,
    *,
    video_codec: str,
    mode: SliceMode,
    bitrate_bps: int,
    faststart: bool,
    timeout_sec: float,
    fallback_timeout_sec: float | None = None,
    primary_encoder: str | None = None,
    fallback_encoder: str | None = None,
) -> None:
    if mode == "copy":
        cmd = build_single_copy_command(
            ffmpeg_bin,
            segment,
            output_path,
            video_codec=video_codec,
            faststart=faststart,
        )
        rc, err = await _run_ffmpeg(cmd, timeout_sec=timeout_sec)
        if rc != 0:
            log.warning("FFmpeg copy slice failed (rc=%s): %s", rc, err or "unknown error")
            raise SliceError("这段切片导出失败，可以点击重试或使用「调整」微调起止时间")
        return

    cmd = build_single_smart_cut_command(
        ffmpeg_bin,
        segment,
        output_path,
        video_codec=video_codec,
        video_encoder=primary_encoder,
        bitrate_bps=bitrate_bps,
        faststart=faststart,
    )
    rc, err = await _run_ffmpeg(cmd, timeout_sec=timeout_sec)
    if (
        rc != 0
        and fallback_encoder is not None
        and fallback_encoder != primary_encoder
    ):
        log.warning(
            "smart_cut hardware encoder %s failed (rc=%s: %s); falling back to %s",
            primary_encoder,
            rc,
            err,
            fallback_encoder,
        )
        with contextlib.suppress(OSError):
            output_path.unlink()
        fb_cmd = build_single_smart_cut_command(
            ffmpeg_bin,
            segment,
            output_path,
            video_codec=video_codec,
            video_encoder=fallback_encoder,
            bitrate_bps=bitrate_bps,
            faststart=faststart,
        )
        fb_timeout = fallback_timeout_sec if fallback_timeout_sec is not None else timeout_sec
        rc, err = await _run_ffmpeg(fb_cmd, timeout_sec=fb_timeout)
    if rc != 0:
        log.warning("FFmpeg smart_cut slice failed (rc=%s): %s", rc, err or "unknown error")
        raise SliceError("这段切片导出失败，可以点击重试或使用「调整」微调起止时间")


async def export_slice_files(
    *,
    start_ms: int,
    end_ms: int,
    parts: Sequence[RawPartSliceInput],
    output_mp4_path: Path,
    video_codec: str,
    mode: SliceMode = "copy",
    bitrate_bps: int = 0,
    ffmpeg_path: Path | None = None,
    timeout_sec: float | None = None,
    temp_tag: str = "slice",
) -> ExportResult:
    """Execute FFmpeg slicing (``copy`` or ``smart_cut``, single or multi-part) + thumbnail."""
    ffmpeg_bin = ffmpeg_path or detect_ffmpeg()
    if ffmpeg_bin is None:
        raise SliceError("视频处理组件缺失，请重新安装 LiveCut")

    mapped = map_interval_to_parts(start_ms, end_ms, parts)
    for seg in mapped.segments:
        if not seg.file_path.is_file() or seg.file_path.stat().st_size == 0:
            log.warning("Missing or empty raw file during slice: %s", seg.file_path)
            raise SliceError("原始录制文件缺失或损坏，无法导出这段切片")

    clip_duration_sec = max(0.0, (end_ms - start_ms) / 1000.0)
    effective_timeout = (
        max(5.0, float(timeout_sec))
        if timeout_sec is not None
        else compute_slice_timeout_sec(clip_duration_sec, mode=mode, base_timeout_sec=120.0)
    )
    fallback_timeout = compute_slice_timeout_sec(
        clip_duration_sec,
        mode=mode,
        base_timeout_sec=effective_timeout,
        is_software_fallback=True,
    )

    primary_encoder: str | None = None
    fallback_encoder: str | None = None
    if mode == "smart_cut":
        encoders = await detect_available_encoders(ffmpeg_bin)
        primary_encoder = select_smart_cut_video_encoder(
            video_codec, encoders, prefer_hardware=True
        )
        sw_enc = select_smart_cut_video_encoder(
            video_codec, encoders, prefer_hardware=False
        )
        if primary_encoder != sw_enc:
            fallback_encoder = sw_enc

    output_mp4_path.parent.mkdir(parents=True, exist_ok=True)
    run_token = uuid.uuid4().hex[:8]
    tmp_mp4_path = output_mp4_path.with_name(f".{output_mp4_path.stem}.{run_token}.tmp.mp4")

    try:
        with contextlib.suppress(OSError):
            tmp_mp4_path.unlink()

        if len(mapped.segments) == 1:
            await _export_single_segment(
                ffmpeg_bin,
                mapped.segments[0],
                tmp_mp4_path,
                video_codec=video_codec,
                mode=mode,
                bitrate_bps=bitrate_bps,
                faststart=True,
                timeout_sec=effective_timeout,
                fallback_timeout_sec=fallback_timeout,
                primary_encoder=primary_encoder,
                fallback_encoder=fallback_encoder,
            )
        else:
            work_dir = output_mp4_path.parent / f".concat_{temp_tag}_{os.getpid()}_{run_token}"
            work_dir.mkdir(parents=True, exist_ok=True)
            try:
                seg_files: list[Path] = []
                for idx, seg in enumerate(mapped.segments):
                    seg_out = work_dir / f"seg_{idx:03d}.mp4"
                    await _export_single_segment(
                        ffmpeg_bin,
                        seg,
                        seg_out,
                        video_codec=video_codec,
                        mode=mode,
                        bitrate_bps=bitrate_bps,
                        faststart=False,
                        timeout_sec=effective_timeout,
                        fallback_timeout_sec=fallback_timeout,
                        primary_encoder=primary_encoder,
                        fallback_encoder=fallback_encoder,
                    )
                    if not seg_out.is_file() or seg_out.stat().st_size == 0:
                        log.warning(
                            "Cross-gap slice segment %d output is empty for %s",
                            idx + 1,
                            output_mp4_path,
                        )
                        raise SliceError("这段切片导出失败，可以点击重试或使用「调整」微调起止时间")
                    seg_files.append(seg_out)

                list_txt = work_dir / "list.txt"
                list_lines = [f"file '{_escape_concat_path(p)}'\n" for p in seg_files]
                list_txt.write_text("".join(list_lines), encoding="utf-8")

                concat_cmd = build_concat_copy_command(
                    ffmpeg_bin,
                    list_txt,
                    tmp_mp4_path,
                    video_codec=video_codec,
                )
                rc, err = await _run_ffmpeg(concat_cmd, timeout_sec=effective_timeout)
                if rc != 0:
                    log.warning(
                        "FFmpeg concat slice failed (rc=%s): %s",
                        rc,
                        err or "unknown error",
                    )
                    raise SliceError("这段切片导出失败，可以点击重试或使用「调整」微调起止时间")
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)

        if not tmp_mp4_path.is_file() or tmp_mp4_path.stat().st_size == 0:
            log.warning("Exported slice file is empty: %s", tmp_mp4_path)
            raise SliceError("这段时间里没有录到有效画面，请调整起止时间后重试")

        os.replace(tmp_mp4_path, output_mp4_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_mp4_path.unlink()
        raise

    size_bytes = output_mp4_path.stat().st_size
    thumb_target = output_mp4_path.with_suffix(".jpg")
    thumb_created = await generate_thumbnail(
        ffmpeg_bin,
        output_mp4_path,
        thumb_target,
        timeout_sec=min(20.0, effective_timeout),
    )

    actual_start_ms = (
        mapped.segments[0].logical_start_ms + mapped.segments[0].part_ss_ms
        if mode == "smart_cut"
        else mapped.actual_start_ms
    )

    return ExportResult(
        mp4_path=output_mp4_path,
        thumb_path=thumb_created,
        size_bytes=size_bytes,
        actual_start_ms=actual_start_ms,
        actual_end_ms=mapped.actual_end_ms,
        has_gap=mapped.has_gap,
        gap_ms=mapped.gap_ms,
    )


async def export_master_mp4(
    *,
    parts: Sequence[RawPartSliceInput],
    output_mp4_path: Path,
    video_codec: str,
    ffmpeg_path: Path | None = None,
    timeout_sec: float = 600.0,
    temp_tag: str = "master",
) -> int:
    """Losslessly remux/concat all raw master ``part_*.flv`` files into a single MP4."""
    ffmpeg_bin = ffmpeg_path or detect_ffmpeg()
    if ffmpeg_bin is None:
        raise SliceError("视频处理组件缺失，请重新安装 LiveCut")

    ordered = sorted(parts, key=lambda p: (p.part_index, p.logical_start_ms))
    valid_parts = [p for p in ordered if p.file_path.is_file() and p.file_path.stat().st_size > 0]
    if not valid_parts:
        raise SliceError("未找到可用的原始录制文件，无法导出整场录像")

    output_mp4_path.parent.mkdir(parents=True, exist_ok=True)
    run_token = uuid.uuid4().hex[:8]
    tmp_mp4_path = output_mp4_path.with_name(f".{output_mp4_path.stem}.{run_token}.tmp.mp4")

    try:
        with contextlib.suppress(OSError):
            tmp_mp4_path.unlink()

        if len(valid_parts) == 1:
            cmd = build_master_single_copy_command(
                ffmpeg_bin,
                valid_parts[0].file_path,
                tmp_mp4_path,
                video_codec=video_codec,
            )
            rc, err = await _run_ffmpeg(cmd, timeout_sec=timeout_sec)
            if rc != 0:
                log.warning("FFmpeg master remux failed (rc=%s): %s", rc, err or "unknown error")
                raise SliceError("整场录像导出失败，请点击重试")
        else:
            work_dir = (
                output_mp4_path.parent / f".master_concat_{temp_tag}_{os.getpid()}_{run_token}"
            )
            work_dir.mkdir(parents=True, exist_ok=True)
            try:
                list_txt = work_dir / "list.txt"
                list_lines = [f"file '{_escape_concat_path(p.file_path)}'\n" for p in valid_parts]
                list_txt.write_text("".join(list_lines), encoding="utf-8")

                concat_cmd = build_concat_copy_command(
                    ffmpeg_bin,
                    list_txt,
                    tmp_mp4_path,
                    video_codec=video_codec,
                )
                rc, err = await _run_ffmpeg(concat_cmd, timeout_sec=timeout_sec)
                if rc != 0:
                    log.warning(
                        "FFmpeg master concat failed (rc=%s): %s", rc, err or "unknown error"
                    )
                    raise SliceError("整场录像导出失败，请点击重试")
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)

        if not tmp_mp4_path.is_file() or tmp_mp4_path.stat().st_size == 0:
            log.warning("Exported master MP4 is empty: %s", tmp_mp4_path)
            raise SliceError("整场录像导出结果为空，请检查原始录制文件后重试")

        os.replace(tmp_mp4_path, output_mp4_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_mp4_path.unlink()
        raise

    return output_mp4_path.stat().st_size


class ClipSlicer:
    """Bounded async worker pool executing clip exports and updating DB / subscribers."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        *,
        clock: Clock | None = None,
        on_clip_updated: ClipUpdatedCallback | None = None,
        max_concurrency: int = 2,
        ffmpeg_path: Path | None = None,
        timeout_sec: float = 120.0,
    ) -> None:
        self._conn = conn
        self._clock: Clock = clock or get_clock()
        self._on_clip_updated = on_clip_updated
        self._semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))
        self._ffmpeg_path = ffmpeg_path
        self._timeout_sec = max(5.0, float(timeout_sec))
        self._tasks: set[asyncio.Task[None]] = set()
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._shutting_down = False

    @property
    def active_count(self) -> int:
        return len(self._tasks)

    def enqueue(self, job: SliceJob) -> asyncio.Task[None]:
        """Submit a ``SliceJob`` into the bounded worker pool without blocking the caller.

        If an earlier task for the same ``clip_id`` is still in flight (e.g. rapid recut/retry),
        it is cancelled and drained before the newer job executes so temp files and DB updates
        never race.
        """
        if self._shutting_down:
            raise SliceError("切片引擎正在关闭，无法提交新任务")
        prev_task = self._active_tasks.get(job.clip_id)
        if prev_task is not None and not prev_task.done():
            prev_task.cancel()

        loop = asyncio.get_running_loop()
        task = loop.create_task(
            self._run_job(job, prev_task=prev_task),
            name=f"slice-{job.clip_id}",
        )
        self._active_tasks[job.clip_id] = task
        self._tasks.add(task)

        def _on_done(done_task: asyncio.Task[None]) -> None:
            self._tasks.discard(done_task)
            if self._active_tasks.get(job.clip_id) is done_task:
                self._active_tasks.pop(job.clip_id, None)

        task.add_done_callback(_on_done)
        return task

    async def _notify(self, row: dict[str, object] | None) -> None:
        if row is None or self._on_clip_updated is None:
            return
        model = ClipModel.model_validate(row)
        try:
            await self._on_clip_updated(model)
        except Exception as exc:  # noqa: BLE001
            log.warning("on_clip_updated callback failed for %s: %s", model.id, exc)

    async def _run_job(
        self,
        job: SliceJob,
        *,
        prev_task: asyncio.Task[None] | None = None,
    ) -> None:
        current_task = asyncio.current_task()
        if prev_task is not None and not prev_task.done():
            prev_task.cancel()
            await asyncio.gather(prev_task, return_exceptions=True)

        if self._active_tasks.get(job.clip_id) is not current_task:
            return

        async with self._semaphore:
            if self._active_tasks.get(job.clip_id) is not current_task:
                return

            exporting_row = await clips_repo.update_clip(
                self._conn,
                job.clip_id,
                status="exporting",
                clear_error=True,
                clock=self._clock,
            )
            await self._notify(exporting_row)

            clip_duration_sec = max(0.0, (job.end_ms - job.start_ms) / 1000.0)
            effective_timeout = compute_slice_timeout_sec(
                clip_duration_sec,
                mode=job.mode,
                base_timeout_sec=self._timeout_sec,
            )

            try:
                result = await export_slice_files(
                    start_ms=job.start_ms,
                    end_ms=job.end_ms,
                    parts=job.parts,
                    output_mp4_path=job.output_mp4_path,
                    video_codec=job.video_codec,
                    mode=job.mode,
                    bitrate_bps=job.bitrate_bps,
                    ffmpeg_path=self._ffmpeg_path,
                    timeout_sec=effective_timeout,
                    temp_tag=job.clip_id,
                )
            except asyncio.CancelledError:
                log.info("Slice job %s cancelled", job.clip_id)
                raise
            except Exception as exc:  # noqa: BLE001
                if self._active_tasks.get(job.clip_id) is not current_task:
                    return
                log.warning("Slice job %s failed: %s", job.clip_id, exc)
                failed_row = await clips_repo.update_clip(
                    self._conn,
                    job.clip_id,
                    status="failed",
                    error=str(exc),
                    clock=self._clock,
                )
                await self._notify(failed_row)
                return

            if self._active_tasks.get(job.clip_id) is not current_task:
                return

            ready_row = await clips_repo.update_clip(
                self._conn,
                job.clip_id,
                actual_start_ms=result.actual_start_ms,
                actual_end_ms=result.actual_end_ms,
                has_gap=result.has_gap,
                gap_ms=result.gap_ms,
                thumb_name=result.thumb_path.name if result.thumb_path is not None else None,
                size_bytes=result.size_bytes,
                status="ready",
                clear_error=True,
                clock=self._clock,
            )
            await self._notify(ready_row)

    async def wait_idle(self, timeout_sec: float | None = None) -> None:
        """Wait until all currently queued and running slice jobs have completed."""
        async def _drain() -> None:
            while self._tasks:
                snapshot = tuple(self._tasks)
                await asyncio.gather(*snapshot, return_exceptions=True)

        if timeout_sec is not None:
            await asyncio.wait_for(_drain(), timeout=timeout_sec)
        else:
            await _drain()

    async def shutdown(self, *, wait_timeout_sec: float = 10.0) -> None:
        """Gracefully wait for in-flight slice jobs, cancelling stragglers after timeout."""
        self._shutting_down = True
        if not self._tasks:
            return
        try:
            await self.wait_idle(timeout_sec=wait_timeout_sec)
        except TimeoutError:
            log.warning(
                "ClipSlicer shutdown timed out with %d active task(s); cancelling",
                len(self._tasks),
            )
            remaining = tuple(self._tasks)
            for task in remaining:
                task.cancel()
            await asyncio.gather(*remaining, return_exceptions=True)
