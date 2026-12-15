"""Single-process FFmpeg FLV live stream ingest pipe (SPEC 4.2).

Spawns ONE FFmpeg subprocess per live stream source and emits a single FLV byte stream
to ``pipe:1`` (stdout):
- Network URLs: ``-c copy -flush_packets 1 -f flv pipe:1`` with ``-rw_timeout``,
  CRLF ``-headers``, and proxy-stripped environment (``strip_proxy_env``).
- Simulated sources (``SimStreamSpec``): real-time ``-re`` ``lavfi`` ``testsrc2`` + ``sine``
  encoded to H.264 (or HEVC via VideoToolbox / libx265) + AAC in FLV format.

Guaranteed clean subprocess termination and reaping in ``stop()`` (no zombies).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import platform
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.config import strip_proxy_env
from app.core.paths import detect_ffmpeg

log = logging.getLogger("ingest_pipe")

FLV_READ_SIZE = 16384
DEFAULT_RW_TIMEOUT_US = 15_000_000  # 15 seconds for HTTP/FLV streams


class FFmpegNotFoundError(RuntimeError):
    """Raised when no FFmpeg binary is detected on the host."""


@dataclass(frozen=True)
class SimStreamSpec:
    """Parameters for generating a real-time synthetic FLV stream via FFmpeg lavfi."""

    width: int
    height: int
    fps: float = 60.0
    video_codec: Literal["h264", "hevc"] = "h264"
    bitrate_kbps: int = 2500
    gop_frames: int | None = None
    audio_freq_hz: int = 440
    duration_sec: float | None = None
    realtime: bool = True

    @property
    def effective_gop(self) -> int:
        if self.gop_frames is not None and self.gop_frames > 0:
            return self.gop_frames
        return max(1, int(round(self.fps)))


class _DropOldestByteQueue:
    """Bounded async byte-chunk queue that drops oldest chunks when full."""

    def __init__(self, max_chunks: int = 1024) -> None:
        self._max_chunks = max(2, max_chunks)
        self._buf: deque[bytes] = deque()
        self._closed = False
        self._notify = asyncio.Event()
        self.dropped_chunks = 0

    def push(self, chunk: bytes) -> None:
        if self._closed or not chunk:
            return
        while len(self._buf) >= self._max_chunks:
            self._buf.popleft()
            self.dropped_chunks += 1
        self._buf.append(chunk)
        self._notify.set()

    def close(self) -> None:
        self._closed = True
        self._notify.set()

    def clear(self) -> None:
        self._buf.clear()

    async def iter_chunks(self) -> AsyncIterator[bytes]:
        while True:
            while self._buf:
                yield self._buf.popleft()
            if self._closed:
                return
            self._notify.clear()
            if not self._buf and not self._closed:
                await self._notify.wait()


def format_ffmpeg_headers(headers: Mapping[str, str] | None) -> str | None:
    """Serialize HTTP headers into FFmpeg's CRLF-delimited ``-headers`` string."""
    if not headers:
        return None
    lines: list[str] = []
    for k, v in headers.items():
        key = k.strip().replace("\r", "").replace("\n", "")
        val = v.strip().replace("\r", "").replace("\n", "")
        if key and val:
            lines.append(f"{key}: {val}")
    if not lines:
        return None
    return "\r\n".join(lines) + "\r\n"


def build_network_ingest_command(
    ffmpeg_bin: Path | str,
    source_url: str,
    *,
    headers: Mapping[str, str] | None = None,
    rw_timeout_us: int | None = DEFAULT_RW_TIMEOUT_US,
    realtime: bool = False,
) -> list[str]:
    """Build single-output copy-remux FLV FFmpeg command for a network or file source."""
    cmd: list[str] = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-fflags",
        "+discardcorrupt",
    ]
    is_http = source_url.lower().startswith(("http://", "https://"))
    if is_http:
        if rw_timeout_us is not None and rw_timeout_us > 0:
            cmd.extend(["-rw_timeout", str(rw_timeout_us)])
        hdr_str = format_ffmpeg_headers(headers)
        if hdr_str:
            cmd.extend(["-headers", hdr_str])
    if realtime:
        cmd.append("-re")
    cmd.extend(
        [
            "-i",
            source_url,
            "-map",
            "0:v?",
            "-map",
            "0:a?",
            "-c",
            "copy",
            "-flush_packets",
            "1",
            "-f",
            "flv",
            "pipe:1",
        ]
    )
    return cmd


def build_sim_ingest_command(
    ffmpeg_bin: Path | str,
    spec: SimStreamSpec,
    *,
    prefer_videotoolbox: bool | None = None,
) -> list[str]:
    """Build FFmpeg command generating a real-time lavfi testsrc2 + sine FLV stream."""
    fps_str = f"{spec.fps:g}"
    video_src = f"testsrc2=size={spec.width}x{spec.height}:rate={fps_str}"
    audio_src = f"sine=frequency={spec.audio_freq_hz}:sample_rate=44100"
    if spec.duration_sec is not None and spec.duration_sec > 0:
        video_src += f":duration={spec.duration_sec:g}"
        audio_src += f":duration={spec.duration_sec:g}"

    use_vt = (
        prefer_videotoolbox
        if prefer_videotoolbox is not None
        else (platform.system() == "Darwin")
    )
    gop = spec.effective_gop

    cmd: list[str] = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
    ]
    if spec.realtime:
        cmd.append("-re")
    cmd.extend(["-f", "lavfi", "-i", video_src])
    if spec.realtime:
        cmd.append("-re")
    cmd.extend(["-f", "lavfi", "-i", audio_src])

    if spec.video_codec == "hevc":
        if use_vt:
            cmd.extend(
                [
                    "-c:v",
                    "hevc_videotoolbox",
                    "-b:v",
                    f"{spec.bitrate_kbps}k",
                    "-g",
                    str(gop),
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
        else:
            cmd.extend(
                [
                    "-c:v",
                    "libx265",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-b:v",
                    f"{spec.bitrate_kbps}k",
                    "-g",
                    str(gop),
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
    else:
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "zerolatency",
                "-pix_fmt",
                "yuv420p",
                "-g",
                str(gop),
                "-keyint_min",
                str(gop),
                "-sc_threshold",
                "0",
                "-b:v",
                f"{spec.bitrate_kbps}k",
            ]
        )

    cmd.extend(
        [
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "128k",
            "-flush_packets",
            "1",
            "-f",
            "flv",
            "pipe:1",
        ]
    )
    return cmd


class IngestPipe:
    """Manages one FFmpeg subprocess producing a single FLV output stream."""

    def __init__(
        self,
        *,
        ffmpeg_path: Path | None = None,
        flv_queue_max: int = 1024,
        rw_timeout_us: int | None = DEFAULT_RW_TIMEOUT_US,
        terminate_timeout_sec: float = 2.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ffmpeg_override = ffmpeg_path
        self._flv_queue = _DropOldestByteQueue(flv_queue_max)
        self._rw_timeout_us = rw_timeout_us
        self._terminate_timeout_sec = terminate_timeout_sec
        self._monotonic = monotonic

        self._proc: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._exited = asyncio.Event()
        self._first_data_event = asyncio.Event()
        self._stopped = False

        self._stderr_tail: deque[str] = deque(maxlen=25)
        self._bytes_flv = 0
        self._last_data_at: float | None = None
        self._returncode: int | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and not self._stopped

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def exited(self) -> asyncio.Event:
        return self._exited

    @property
    def first_data_event(self) -> asyncio.Event:
        return self._first_data_event

    @property
    def returncode(self) -> int | None:
        if self._proc is not None and self._proc.returncode is not None:
            return self._proc.returncode
        return self._returncode

    @property
    def bytes_flv(self) -> int:
        return self._bytes_flv

    @property
    def last_data_at(self) -> float | None:
        return self._last_data_at

    @property
    def last_stderr(self) -> str:
        return "\n".join(self._stderr_tail)

    def _resolve_ffmpeg(self) -> Path:
        ffmpeg_bin = self._ffmpeg_override or detect_ffmpeg()
        if ffmpeg_bin is None:
            log.warning("ffmpeg binary not found (dev: brew install ffmpeg)")
            raise FFmpegNotFoundError("视频处理组件缺失或版本过低，请重新安装 LiveCut")
        return ffmpeg_bin

    async def start_url(
        self,
        source_url: str,
        *,
        headers: Mapping[str, str] | None = None,
        realtime: bool = False,
    ) -> None:
        """Spawn FFmpeg to copy-remux a network or file stream into FLV on stdout."""
        ffmpeg_bin = self._resolve_ffmpeg()
        cmd = build_network_ingest_command(
            ffmpeg_bin,
            source_url,
            headers=headers,
            rw_timeout_us=self._rw_timeout_us,
            realtime=realtime,
        )
        await self._spawn(cmd)

    async def start_sim(self, spec: SimStreamSpec) -> None:
        """Spawn FFmpeg to synthesize a real-time test FLV stream."""
        ffmpeg_bin = self._resolve_ffmpeg()
        cmd = build_sim_ingest_command(ffmpeg_bin, spec)
        await self._spawn(cmd)

    async def _spawn(self, cmd: list[str]) -> None:
        if self._proc is not None:
            raise RuntimeError("IngestPipe has already been started")

        clean_env = strip_proxy_env()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=clean_env,
        )
        assert proc.stdout is not None
        assert proc.stderr is not None
        self._proc = proc
        loop = asyncio.get_running_loop()
        t_flv = loop.create_task(self._read_flv(proc.stdout))
        t_err = loop.create_task(self._read_stderr(proc.stderr))
        t_wait = loop.create_task(self._watch_exit(proc, t_flv))
        self._tasks = [t_flv, t_err, t_wait]

    async def _read_flv(self, stdout: asyncio.StreamReader) -> None:
        try:
            while True:
                chunk = await stdout.read(FLV_READ_SIZE)
                if not chunk:
                    break
                self._bytes_flv += len(chunk)
                self._last_data_at = self._monotonic()
                self._first_data_event.set()
                self._flv_queue.push(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.debug("IngestPipe FLV reader ended with error: %s", exc)
        finally:
            self._flv_queue.close()

    async def _read_stderr(self, stderr: asyncio.StreamReader) -> None:
        try:
            while True:
                raw = await stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr_tail.append(line)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    async def _watch_exit(
        self,
        proc: asyncio.subprocess.Process,
        t_flv: asyncio.Task[Any],
    ) -> None:
        try:
            rc = await proc.wait()
            self._returncode = rc
            with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait_for(t_flv, timeout=1.0)
        except asyncio.CancelledError:
            raise
        finally:
            self._flv_queue.close()
            self._exited.set()

    async def flv_stream(self) -> AsyncIterator[bytes]:
        async for chunk in self._flv_queue.iter_chunks():
            yield chunk

    async def stop(self) -> None:
        """Terminate FFmpeg cleanly, cancel readers, and reap the subprocess."""
        self._stopped = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=self._terminate_timeout_sec)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
        if proc is not None:
            self._returncode = proc.returncode

        for task in self._tasks:
            if not task.done():
                task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()

        self._flv_queue.close()
        self._exited.set()
