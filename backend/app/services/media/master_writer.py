"""Streaming FLV master recorder with 3 s GOP prebuffer, 0-based PTS rebasing, and async disk I/O.

Designed to attach as a ``TagSink`` on ``RecordRuntime`` alongside ``StreamHub`` so starting or
stopping recording never restarts ``IngestPipe`` or interrupts live preview (SPEC 4.2).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import queue
import threading
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from app.services.media.flv import FLV_HEADER_LEN, TAG_HEADER_LEN, FlvTag

log = logging.getLogger("master_writer")

MAX_PREBUFFER_CAP_SEC = 4.0
DEFAULT_FLUSH_INTERVAL_SEC = 0.5
_INIT_TAG_ORDER: tuple[str, ...] = ("script", "video_seq", "audio_seq")


@dataclass(frozen=True)
class _FlushCommand:
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[int]


@dataclass(frozen=True)
class _CloseCommand:
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[int]


_QueueItem = bytes | _FlushCommand | _CloseCommand


class _DiskWriterThread:
    """Sequential disk writer thread draining complete FLV tag batches off the event loop."""

    def __init__(
        self,
        file_handle: BinaryIO,
        *,
        file_path: Path,
        flush_interval_sec: float = DEFAULT_FLUSH_INTERVAL_SEC,
    ) -> None:
        self._file = file_handle
        self._file_path = file_path
        self._flush_interval = max(0.1, min(2.0, flush_interval_sec))
        self._queue: queue.SimpleQueue[_QueueItem] = queue.SimpleQueue()
        self._written_bytes = 0
        self._closed = False
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run,
            name=f"flv-writer-{file_path.name}",
            daemon=True,
        )
        self._thread.start()

    @classmethod
    async def open(
        cls,
        file_path: Path,
        *,
        flush_interval_sec: float = DEFAULT_FLUSH_INTERVAL_SEC,
    ) -> _DiskWriterThread:
        def _open_sync() -> BinaryIO:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            return file_path.open("wb")

        fh = await asyncio.to_thread(_open_sync)
        return cls(fh, file_path=file_path, flush_interval_sec=flush_interval_sec)

    @property
    def written_bytes(self) -> int:
        return self._written_bytes

    @property
    def error(self) -> BaseException | None:
        return self._error

    def enqueue(self, payload: bytes) -> None:
        """Enqueue a complete FLV header / tag byte batch (non-blocking)."""
        if self._closed or not payload:
            return
        self._queue.put(payload)

    async def flush(self) -> int:
        """Wait until all previously enqueued complete FLV tags are flushed to OS buffers."""
        if self._closed:
            return self._written_bytes
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[int] = loop.create_future()
        self._queue.put(_FlushCommand(loop=loop, future=fut))
        return await fut

    async def close(self) -> int:
        """Drain remaining complete tags, flush, close file handle, and join the writer thread."""
        if self._closed:
            return self._written_bytes
        self._closed = True
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[int] = loop.create_future()
        self._queue.put(_CloseCommand(loop=loop, future=fut))
        try:
            return await fut
        finally:
            await asyncio.to_thread(self._thread.join, 5.0)

    def close_nowait(self) -> None:
        """Best-effort fire-and-forget close for defensive reset paths."""
        if self._closed:
            return
        self._closed = True
        try:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[int] = loop.create_future()
            self._queue.put(_CloseCommand(loop=loop, future=fut))
        except RuntimeError:
            # No running event loop: best-effort flush & close synchronously
            self._queue.put(b"")
            with contextlib.suppress(OSError):
                self._file.flush()
            with contextlib.suppress(OSError):
                self._file.close()

    def _resolve_future(
        self,
        loop: asyncio.AbstractEventLoop,
        future: asyncio.Future[int],
        exc: BaseException | None,
    ) -> None:
        def _finish() -> None:
            if future.done():
                return
            if exc is not None:
                future.set_exception(exc)
            else:
                future.set_result(self._written_bytes)

        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_finish)

    def _write_batch(self, chunks: list[bytes]) -> None:
        if not chunks or self._error is not None:
            return
        data = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        try:
            self._file.write(data)
            self._written_bytes += len(data)
        except BaseException as exc:  # noqa: BLE001
            self._error = exc
            log.error("Failed writing FLV master %s: %s", self._file_path, exc)

    def _flush_file(self) -> None:
        if self._error is not None:
            return
        try:
            self._file.flush()
        except BaseException as exc:  # noqa: BLE001
            self._error = exc
            log.error("Failed flushing FLV master %s: %s", self._file_path, exc)

    def _run(self) -> None:
        last_flush = time.monotonic()
        dirty = False
        try:
            while True:
                try:
                    first = self._queue.get(timeout=self._flush_interval)
                except queue.Empty:
                    if dirty:
                        self._flush_file()
                        dirty = False
                        last_flush = time.monotonic()
                    continue

                items: list[_QueueItem] = [first]
                # Coalesce immediately available items to minimize write syscalls while
                # preserving strict FIFO ordering and complete FLV tag boundaries.
                while not isinstance(items[-1], _CloseCommand):
                    try:
                        items.append(self._queue.get_nowait())
                    except queue.Empty:
                        break

                pending_bytes: list[bytes] = []
                flush_cmds: list[_FlushCommand] = []
                close_cmd: _CloseCommand | None = None
                for item in items:
                    if isinstance(item, bytes):
                        if item:
                            pending_bytes.append(item)
                    elif isinstance(item, _FlushCommand):
                        flush_cmds.append(item)
                    else:
                        close_cmd = item

                if pending_bytes:
                    self._write_batch(pending_bytes)
                    dirty = True

                now = time.monotonic()
                should_flush = (
                    bool(flush_cmds)
                    or close_cmd is not None
                    or (dirty and now - last_flush >= self._flush_interval)
                )
                if should_flush:
                    self._flush_file()
                    dirty = False
                    last_flush = now

                for fcmd in flush_cmds:
                    self._resolve_future(fcmd.loop, fcmd.future, self._error)

                if close_cmd is not None:
                    try:
                        self._file.close()
                    except BaseException as exc:  # noqa: BLE001
                        if self._error is None:
                            self._error = exc
                    self._resolve_future(close_cmd.loop, close_cmd.future, self._error)
                    return
        finally:
            if not self._file.closed:
                with contextlib.suppress(OSError):
                    self._file.flush()
                with contextlib.suppress(OSError):
                    self._file.close()


class FlvMasterWriter:
    """Maintains a GOP prebuffer during preview and writes PTS-rebased ``part_NNN.flv`` files."""

    def __init__(
        self,
        *,
        prebuffer_gop_sec: float = 3.0,
        flush_interval_sec: float = DEFAULT_FLUSH_INTERVAL_SEC,
    ) -> None:
        self._flush_interval_sec = flush_interval_sec
        self._max_prebuffer_ms: int = 3000
        self.set_prebuffer_sec(prebuffer_gop_sec)

        # Preview / prebuffer state (always active while connected)
        self._header: bytes | None = None
        self._init_tags: dict[str, FlvTag] = {}
        self._gop_buffer: deque[FlvTag] = deque()

        # Active recording part state
        self._writer: _DiskWriterThread | None = None
        self._file_path: Path | None = None
        self._logical_start_ms: int = 0
        self._base_ts_ms: int | None = None
        self._duration_ms: int = 0
        self._enqueued_bytes: int = 0
        self._keyframes_ms: list[int] = []
        self._header_written: bool = False
        self._written_init_keys: set[str] = set()
        self._last_written_video_seq: bytes | None = None
        self._last_written_audio_seq: bytes | None = None
        self._error: BaseException | None = None

    def set_prebuffer_sec(self, sec: float) -> None:
        clamped = max(1.0, min(MAX_PREBUFFER_CAP_SEC, float(sec)))
        self._max_prebuffer_ms = int(round(clamped * 1000))

    @property
    def is_recording(self) -> bool:
        return self._writer is not None

    @property
    def has_prebuffer(self) -> bool:
        return self._header is not None and len(self._gop_buffer) > 0

    @property
    def has_written_media(self) -> bool:
        return self._writer is not None and self._base_ts_ms is not None

    @property
    def logical_start_ms(self) -> int:
        return self._logical_start_ms

    @property
    def duration_ms(self) -> int:
        return self._duration_ms

    @property
    def size_bytes(self) -> int:
        if self._writer is not None:
            return max(self._writer.written_bytes, self._enqueued_bytes)
        return self._enqueued_bytes

    @property
    def keyframes_ms(self) -> list[int]:
        return list(self._keyframes_ms)

    @property
    def error(self) -> BaseException | None:
        if self._writer is not None and self._writer.error is not None:
            self._error = self._writer.error
        return self._error

    def current_logical_ms(self) -> int:
        """Return current logical timeline position (ms) of the active master part."""
        return self._logical_start_ms + self._duration_ms

    def _update_gop_prebuffer(self, tag: FlvTag) -> None:
        if tag.is_keyframe:
            self._gop_buffer.clear()
            self._gop_buffer.append(tag)
            return
        if not self._gop_buffer:
            return
        span_ms = tag.timestamp_ms - self._gop_buffer[0].timestamp_ms
        if span_ms < -500:
            return
        if span_ms > self._max_prebuffer_ms:
            # Guard against abnormally long GOPs exceeding 4 s cap: drop until next keyframe.
            self._gop_buffer.clear()
            return
        self._gop_buffer.append(tag)

    def _record_media_tag(self, tag: FlvTag, out_chunks: list[bytes]) -> None:
        if self._base_ts_ms is None:
            if not tag.is_keyframe:
                return
            self._base_ts_ms = tag.timestamp_ms
            rel_ts = 0
        else:
            rel_ts = max(0, tag.timestamp_ms - self._base_ts_ms)

        rebased = tag.with_timestamp(rel_ts)
        out_chunks.append(rebased.raw)

        if rel_ts > self._duration_ms:
            self._duration_ms = rel_ts
        if tag.is_keyframe and (not self._keyframes_ms or rel_ts > self._keyframes_ms[-1]):
            self._keyframes_ms.append(rel_ts)

    def _emit_header_and_init(self, out_chunks: list[bytes]) -> None:
        if self._header is None or self._header_written:
            return
        out_chunks.append(self._header)
        for key in _INIT_TAG_ORDER:
            init_tag = self._init_tags.get(key)
            if init_tag is not None:
                out_chunks.append(init_tag.raw)
                self._written_init_keys.add(key)
                if key == "video_seq":
                    self._last_written_video_seq = init_tag.data
                elif key == "audio_seq":
                    self._last_written_audio_seq = init_tag.data
        self._header_written = True

    def on_parsed_tags(self, header: bytes | None, tags: Sequence[FlvTag]) -> None:
        """``TagSink`` callback invoked synchronously by ``RecordRuntime._pump_flv``."""
        if header is not None and len(header) == FLV_HEADER_LEN and self._header is None:
            self._header = header

        out_chunks: list[bytes] = []
        writer_failed = self._writer is not None and self._writer.error is not None
        if writer_failed and self._writer is not None:
            self._error = self._writer.error
        recording = self._writer is not None and not writer_failed

        if recording and not self._header_written and self._header is not None:
            self._emit_header_and_init(out_chunks)

        for tag in tags:
            if len(tag.raw) < TAG_HEADER_LEN + 4 or tag.is_ignorable_video_info:
                continue

            if tag.is_script:
                zero_script = tag.with_timestamp(0)
                if "script" not in self._init_tags:
                    self._init_tags["script"] = zero_script
                    if (
                        recording
                        and self._header_written
                        and "script" not in self._written_init_keys
                    ):
                        out_chunks.append(zero_script.raw)
                        self._written_init_keys.add("script")
                continue

            if tag.is_sequence_header:
                key = "video_seq" if tag.is_video else "audio_seq"
                zero_seq = tag.with_timestamp(0)
                self._init_tags[key] = zero_seq
                if recording and self._header_written:
                    if key not in self._written_init_keys:
                        out_chunks.append(zero_seq.raw)
                        self._written_init_keys.add(key)
                        if tag.is_video:
                            self._last_written_video_seq = tag.data
                        else:
                            self._last_written_audio_seq = tag.data
                    else:
                        last_written = (
                            self._last_written_video_seq
                            if tag.is_video
                            else self._last_written_audio_seq
                        )
                        if last_written != tag.data:
                            if self._base_ts_ms is None:
                                rel_ts = 0
                            else:
                                rel_ts = max(0, tag.timestamp_ms - self._base_ts_ms)
                                if tag.timestamp_ms == 0 and rel_ts < self._duration_ms:
                                    rel_ts = self._duration_ms
                            out_chunks.append(tag.with_timestamp(rel_ts).raw)
                            if tag.is_video:
                                self._last_written_video_seq = tag.data
                            else:
                                self._last_written_audio_seq = tag.data
                continue

            # Regular audio / video media tag
            self._update_gop_prebuffer(tag)
            if recording:
                if not self._header_written and self._header is not None:
                    self._emit_header_and_init(out_chunks)
                if self._header_written:
                    self._record_media_tag(tag, out_chunks)

        if recording and out_chunks and self._writer is not None:
            batch = out_chunks[0] if len(out_chunks) == 1 else b"".join(out_chunks)
            self._enqueued_bytes += len(batch)
            self._writer.enqueue(batch)

    async def start_part(self, file_path: Path, *, logical_start_ms: int = 0) -> None:
        """Open ``part_NNN.flv`` and immediately flush header + init tags + prebuffered GOP."""
        if self._writer is not None:
            raise RuntimeError("FlvMasterWriter already has an active recording part")

        writer = await _DiskWriterThread.open(
            file_path, flush_interval_sec=self._flush_interval_sec
        )

        # Transition synchronously on the event loop so zero tags are lost or duplicated
        # between the prebuffer snapshot and subsequent live ``on_parsed_tags`` calls.
        self._writer = writer
        self._file_path = file_path
        self._logical_start_ms = max(0, int(logical_start_ms))
        self._base_ts_ms = None
        self._duration_ms = 0
        self._enqueued_bytes = 0
        self._keyframes_ms = []
        self._header_written = False
        self._written_init_keys = set()
        self._last_written_video_seq = None
        self._last_written_audio_seq = None
        self._error = None

        initial_chunks: list[bytes] = []
        if self._header is not None:
            self._emit_header_and_init(initial_chunks)
            if self._gop_buffer:
                for tag in self._gop_buffer:
                    self._record_media_tag(tag, initial_chunks)

        if initial_chunks:
            batch = b"".join(initial_chunks)
            self._enqueued_bytes += len(batch)
            writer.enqueue(batch)

    async def flush(self) -> None:
        """Ensure all complete FLV tags written so far are flushed to disk before slicing."""
        writer = self._writer
        if writer is None:
            return
        written = await writer.flush()
        self._enqueued_bytes = max(self._enqueued_bytes, written)

    async def stop_part(self) -> tuple[int, int, list[int]]:
        """Flush and close ``part_NNN.flv``, returning ``(duration_ms, size_bytes, keyframes)``."""
        writer = self._writer
        self._writer = None
        self._file_path = None
        if writer is None:
            return self._duration_ms, self._enqueued_bytes, list(self._keyframes_ms)

        try:
            written = await writer.close()
        except BaseException as exc:
            self._error = writer.error or exc
            self._enqueued_bytes = writer.written_bytes
            self._base_ts_ms = None
            self._header_written = False
            self._written_init_keys.clear()
            self._last_written_video_seq = None
            self._last_written_audio_seq = None
            raise

        self._enqueued_bytes = written
        result = (self._duration_ms, written, list(self._keyframes_ms))
        self._base_ts_ms = None
        self._header_written = False
        self._written_init_keys.clear()
        self._last_written_video_seq = None
        self._last_written_audio_seq = None
        return result

    def reset(self) -> None:
        """Clear FLV header, init tags, and GOP prebuffer (used on disconnect or room switch)."""
        writer = self._writer
        self._writer = None
        self._file_path = None
        if writer is not None:
            writer.close_nowait()

        self._header = None
        self._init_tags.clear()
        self._gop_buffer.clear()
        self._logical_start_ms = 0
        self._base_ts_ms = None
        self._duration_ms = 0
        self._enqueued_bytes = 0
        self._keyframes_ms.clear()
        self._header_written = False
        self._written_init_keys.clear()
        self._last_written_video_seq = None
        self._last_written_audio_seq = None
        self._error = None
