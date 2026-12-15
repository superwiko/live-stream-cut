"""FFprobe stream/file geometry & codec probing and FFmpeg version checking (SPEC 4.1)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import strip_proxy_env
from app.core.paths import detect_ffmpeg, detect_ffprobe
from app.services.adapters.base import Orientation, ProtocolKind, StreamMeta
from app.services.media.ingest_pipe import format_ffmpeg_headers

log = logging.getLogger("media_probe")

MIN_FFMPEG_VERSION: tuple[int, int] = (6, 1)
_FFMPEG_VERSION_RE = re.compile(
    r"ffmpeg\s+version\s+n?(\d+)\.(\d+)(?:\.(\d+))?", re.IGNORECASE
)


class ProbeError(RuntimeError):
    """Raised when ffprobe fails, times out, or returns no usable video stream."""


@dataclass(frozen=True)
class LocalFileProbe:
    """Probed metadata for a local video file (raw master FLV or exported MP4)."""

    meta: StreamMeta
    duration_ms: int
    size_bytes: int


@dataclass(frozen=True)
class FFmpegVersionInfo:
    """Detected FFmpeg binary version and minimum-version compliance (>= 6.1)."""

    ok: bool
    path: Path | None
    version_raw: str | None
    parsed_version: tuple[int, int] | None
    meets_minimum: bool
    message: str


def normalize_rotation(rotation: int | float) -> int:
    """Normalize any rotation angle (including negatives like -90/-270) into 0/90/180/270."""
    angle = int(round(float(rotation))) % 360
    if angle < 0:
        angle += 360
    # Snap to nearest right angle (0, 90, 180, 270)
    snapped = (round(angle / 90) * 90) % 360
    return int(snapped)


def compute_display_geometry(
    coded_width: int,
    coded_height: int,
    rotation: int | float = 0,
) -> tuple[int, int, Orientation]:
    """Compute display ``(width, height, orientation)`` accounting for rotation metadata."""
    if coded_width <= 0 or coded_height <= 0:
        raise ProbeError(f"Invalid coded video dimensions: {coded_width}x{coded_height}")
    norm_rot = normalize_rotation(rotation)
    if norm_rot in (90, 270):
        display_w, display_h = coded_height, coded_width
    else:
        display_w, display_h = coded_width, coded_height
    orientation: Orientation = "portrait" if display_h > display_w else "landscape"
    return display_w, display_h, orientation


def parse_frame_rate(raw: Any) -> float:
    """Parse an ffprobe rational frame-rate string such as ``'60/1'`` or ``'30000/1001'``."""
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return round(val, 2) if val > 0 else 0.0
    text = str(raw).strip()
    if not text or text == "0/0":
        return 0.0
    if "/" in text:
        num_s, den_s = text.split("/", 1)
        try:
            num = float(num_s)
            den = float(den_s)
        except ValueError:
            return 0.0
        if den <= 0 or num <= 0:
            return 0.0
        return round(num / den, 2)
    try:
        val = float(text)
    except ValueError:
        return 0.0
    return round(val, 2) if val > 0 else 0.0


def _extract_rotation(video_stream: Mapping[str, Any]) -> int:
    side_data = video_stream.get("side_data_list")
    if isinstance(side_data, list):
        for entry in side_data:
            if isinstance(entry, Mapping) and "rotation" in entry:
                raw_rot = entry.get("rotation")
                if raw_rot is not None:
                    try:
                        return normalize_rotation(float(raw_rot))
                    except (TypeError, ValueError):
                        pass

    tags = video_stream.get("tags")
    if isinstance(tags, Mapping):
        for key in ("rotate", "rotation", "ROTATE"):
            raw_rot = tags.get(key)
            if raw_rot is not None:
                try:
                    return normalize_rotation(float(raw_rot))
                except (TypeError, ValueError):
                    pass
    return 0


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def parse_ffprobe_output(
    payload: Mapping[str, Any],
    *,
    stream_url: str = "",
    protocol: ProtocolKind = "flv",
    quality_label: str = "",
    headers: Mapping[str, str] | None = None,
) -> StreamMeta:
    """Parse ``ffprobe -print_format json`` output into a validated ``StreamMeta``."""
    raw_streams = payload.get("streams")
    if not isinstance(raw_streams, list) or not raw_streams:
        raise ProbeError("ffprobe output contains no streams")

    video_stream: Mapping[str, Any] | None = None
    audio_stream: Mapping[str, Any] | None = None
    for stream in raw_streams:
        if not isinstance(stream, Mapping):
            continue
        ctype = str(stream.get("codec_type") or "").lower()
        if ctype == "video" and video_stream is None:
            video_stream = stream
        elif ctype == "audio" and audio_stream is None:
            audio_stream = stream

    if video_stream is None:
        raise ProbeError("ffprobe output contains no video stream")

    coded_width = _safe_int(video_stream.get("width"))
    coded_height = _safe_int(video_stream.get("height"))
    rotation = _extract_rotation(video_stream)
    display_width, display_height, orientation = compute_display_geometry(
        coded_width, coded_height, rotation
    )

    r_fps = parse_frame_rate(video_stream.get("r_frame_rate"))
    avg_fps = parse_frame_rate(video_stream.get("avg_frame_rate"))
    if 0.0 < r_fps <= 240.0:
        fps = r_fps
    elif 0.0 < avg_fps <= 240.0:
        fps = avg_fps
    else:
        fps = r_fps or avg_fps

    video_codec = str(video_stream.get("codec_name") or "").strip().lower()
    audio_codec = (
        str(audio_stream.get("codec_name") or "").strip().lower()
        if audio_stream is not None
        else ""
    )

    fmt = payload.get("format")
    fmt_bitrate = _safe_int(fmt.get("bit_rate")) if isinstance(fmt, Mapping) else 0
    vid_bitrate = _safe_int(video_stream.get("bit_rate"))
    bitrate_bps = vid_bitrate if vid_bitrate > 0 else fmt_bitrate

    return StreamMeta(
        stream_url=stream_url,
        protocol=protocol,
        quality_label=quality_label,
        headers=dict(headers) if headers else {},
        coded_width=coded_width,
        coded_height=coded_height,
        rotation=rotation,
        display_width=display_width,
        display_height=display_height,
        orientation=orientation,
        fps=fps,
        video_codec=video_codec,
        audio_codec=audio_codec,
        bitrate_bps=bitrate_bps,
    )


async def _reap_process(proc: asyncio.subprocess.Process, *, grace_sec: float = 0.5) -> None:
    """Ensure a subprocess is completely terminated and reaped before returning."""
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


async def _run_ffprobe_json(
    target: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout_sec: float = 4.0,
    ffprobe_path: Path | None = None,
) -> dict[str, Any]:
    ffprobe_bin = ffprobe_path or detect_ffprobe()
    if ffprobe_bin is None:
        log.warning("ffprobe binary not found (dev: brew install ffmpeg)")
        raise ProbeError("视频处理组件缺失或版本过低，请重新安装 LiveCut")

    cmd: list[str] = [
        str(ffprobe_bin),
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
    ]
    is_http = target.lower().startswith(("http://", "https://"))
    if is_http:
        rw_us = max(1_000_000, int(timeout_sec * 1_000_000))
        cmd.extend(["-rw_timeout", str(rw_us)])
        hdr_str = format_ffmpeg_headers(headers)
        if hdr_str:
            cmd.extend(["-headers", hdr_str])
    cmd.append(target)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=strip_proxy_env(),
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(), timeout=max(0.5, timeout_sec)
        )
    except TimeoutError as exc:
        await _reap_process(proc)
        raise ProbeError(f"ffprobe timed out after {timeout_sec:.1f}s") from exc
    except BaseException:
        await _reap_process(proc)
        raise

    if proc.returncode != 0:
        err_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise ProbeError(f"ffprobe exited with code {proc.returncode}: {err_text}")

    try:
        parsed = json.loads(stdout_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise ProbeError(f"Invalid ffprobe JSON output: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ProbeError("ffprobe JSON output is not an object")
    return parsed


async def probe_stream(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout_sec: float = 4.0,
    quality_label: str = "",
    protocol: ProtocolKind = "flv",
    ffprobe_path: Path | None = None,
) -> StreamMeta:
    """Probe a live stream URL via ffprobe (proxy-stripped, guaranteed clean exit)."""
    payload = await _run_ffprobe_json(
        url,
        headers=headers,
        timeout_sec=timeout_sec,
        ffprobe_path=ffprobe_path,
    )
    return parse_ffprobe_output(
        payload,
        stream_url=url,
        protocol=protocol,
        quality_label=quality_label,
        headers=headers,
    )


async def probe_local_file(
    path: Path | str,
    *,
    timeout_sec: float = 4.0,
    ffprobe_path: Path | None = None,
) -> LocalFileProbe:
    """Probe a local video file and return ``StreamMeta``, duration_ms, and size_bytes."""
    file_path = Path(path)
    if not file_path.is_file():
        raise ProbeError(f"Local media file not found: {file_path}")
    payload = await _run_ffprobe_json(
        str(file_path),
        headers=None,
        timeout_sec=timeout_sec,
        ffprobe_path=ffprobe_path,
    )
    meta = parse_ffprobe_output(payload, stream_url=str(file_path), protocol="flv")
    fmt = payload.get("format")
    duration_ms = 0
    if isinstance(fmt, Mapping) and fmt.get("duration") is not None:
        with contextlib.suppress(TypeError, ValueError):
            duration_ms = max(0, int(round(float(fmt["duration"]) * 1000)))
    size_bytes = file_path.stat().st_size
    return LocalFileProbe(meta=meta, duration_ms=duration_ms, size_bytes=size_bytes)


def parse_ffmpeg_version(output: str) -> tuple[str | None, tuple[int, int] | None, bool]:
    """Parse the first line of ``ffmpeg -version`` and check whether it is >= 6.1."""
    first_line = ""
    for line in output.splitlines():
        cleaned = line.strip()
        if cleaned:
            first_line = cleaned
            break
    if not first_line:
        return None, None, False
    match = _FFMPEG_VERSION_RE.search(first_line)
    if not match:
        # e.g., git snapshot builds like "ffmpeg version N-118000-g..."
        if "ffmpeg version" in first_line.lower():
            return first_line, None, True
        return first_line, None, False
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = match.group(3)
    ver_str = f"{major}.{minor}.{patch}" if patch is not None else f"{major}.{minor}"
    meets = (major, minor) >= MIN_FFMPEG_VERSION
    return ver_str, (major, minor), meets


async def check_ffmpeg_version(
    *,
    ffmpeg_path: Path | None = None,
    timeout_sec: float = 3.0,
) -> FFmpegVersionInfo:
    """Detect FFmpeg and verify its version is >= 6.1 (required for Enhanced FLV hvc1)."""
    ffmpeg_bin = ffmpeg_path or detect_ffmpeg()
    if ffmpeg_bin is None:
        log.warning("ffmpeg binary not found (dev: brew install ffmpeg)")
        return FFmpegVersionInfo(
            ok=False,
            path=None,
            version_raw=None,
            parsed_version=None,
            meets_minimum=False,
            message="视频处理组件缺失或版本过低，请重新安装 LiveCut",
        )
    proc = await asyncio.create_subprocess_exec(
        str(ffmpeg_bin),
        "-version",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=strip_proxy_env(),
    )
    try:
        stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except TimeoutError:
        await _reap_process(proc)
        return FFmpegVersionInfo(
            ok=False,
            path=ffmpeg_bin,
            version_raw=None,
            parsed_version=None,
            meets_minimum=False,
            message="视频处理组件检测超时，请稍后重试",
        )
    except BaseException:
        await _reap_process(proc)
        raise

    out = stdout_b.decode("utf-8", errors="replace")
    ver_str, parsed, meets = parse_ffmpeg_version(out)
    if proc.returncode != 0 or ver_str is None:
        log.warning("Unable to parse ffmpeg -version output (rc=%s)", proc.returncode)
        return FFmpegVersionInfo(
            ok=False,
            path=ffmpeg_bin,
            version_raw=ver_str,
            parsed_version=parsed,
            meets_minimum=False,
            message="视频处理组件缺失或版本过低，请重新安装 LiveCut",
        )
    if not meets:
        log.warning(
            "FFmpeg version %s is below minimum 6.1 (dev: brew install ffmpeg)", ver_str
        )
        return FFmpegVersionInfo(
            ok=False,
            path=ffmpeg_bin,
            version_raw=ver_str,
            parsed_version=parsed,
            meets_minimum=False,
            message="视频处理组件缺失或版本过低，请重新安装 LiveCut",
        )
    return FFmpegVersionInfo(
        ok=True,
        path=ffmpeg_bin,
        version_raw=ver_str,
        parsed_version=parsed,
        meets_minimum=True,
        message=f"视频处理组件已就绪（{ver_str}）",
    )
