"""FLV tag parsing, 32-bit PTS rebasing, and per-connection fan-out hub (SPEC 4.2 & 5.2).

Supports both legacy FLV (AVC CodecID=7, domestic CDN HEVC CodecID=12) and FFmpeg 6.1+/8.x
Enhanced RTMP/FLV (``ExVideoTagHeader`` 0x80 bit with FourCC ``hvc1`` / ``av01`` / ``vp09``),
while filtering out Enhanced FLV non-frame metadata packets (``PacketTypeMetadata = 4``) that
``mpegts.js`` 1.8.x rejects.

Also exposes 32-bit FLV timestamp inspection (``FlvTag.timestamp_ms``) and immutable timestamp
rewriting (``FlvTag.with_timestamp(new_ts_ms)``) so master FLV segments always rebase to 0 ms.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field

FLV_HEADER_LEN = 13  # 9-byte header + PreviousTagSize0
TAG_HEADER_LEN = 11


@dataclass(frozen=True)
class FlvTag:
    """Immutable FLV tag containing tag_type, payload data, and full raw wire bytes."""

    tag_type: int
    data: bytes
    raw: bytes

    @property
    def is_video(self) -> bool:
        return self.tag_type == 9

    @property
    def is_audio(self) -> bool:
        return self.tag_type == 8

    @property
    def is_script(self) -> bool:
        return self.tag_type == 18

    @property
    def timestamp_ms(self) -> int:
        """Decode the 32-bit FLV tag timestamp (24-bit lower + 8-bit upper extension)."""
        if len(self.raw) < TAG_HEADER_LEN:
            return 0
        return (self.raw[7] << 24) | int.from_bytes(self.raw[4:7], "big")

    def with_timestamp(self, new_ts_ms: int) -> FlvTag:
        """Return a new ``FlvTag`` with its 32-bit timestamp rewritten (without mutating self)."""
        if len(self.raw) < TAG_HEADER_LEN:
            raise ValueError("FLV tag raw bytes shorter than 11-byte header")
        clamped = max(0, int(new_ts_ms)) & 0xFFFFFFFF
        buf = bytearray(self.raw)
        buf[4:7] = (clamped & 0xFFFFFF).to_bytes(3, "big")
        buf[7] = (clamped >> 24) & 0xFF
        return FlvTag(tag_type=self.tag_type, data=self.data, raw=bytes(buf))

    @property
    def is_ignorable_video_info(self) -> bool:
        """Non-frame video info / Enhanced FLV metadata tags unsupported by mpegts.js."""
        if not self.is_video or not self.data:
            return False
        b0 = self.data[0]
        if b0 & 0x80:
            frame_type = (b0 & 0x70) >> 4
            pkt_type = b0 & 0x0F
            # mpegts.js 1.8.x supports PacketType 0 (SequenceStart), 1 (CodedFrames),
            # 2 (SequenceEnd), 3 (CodedFramesX); PacketType 4 (Metadata, e.g. 0xd4 from FFmpeg 8)
            # or FrameType 5 (video info/command) triggers FORMAT_ERROR if forwarded.
            return frame_type == 5 or pkt_type not in (0, 1, 2, 3)
        return ((b0 >> 4) & 0x0F) == 5

    @property
    def is_sequence_header(self) -> bool:
        if self.is_video and len(self.data) >= 2:
            b0 = self.data[0]
            if b0 & 0x80:
                frame_type = (b0 & 0x70) >> 4
                pkt_type = b0 & 0x0F
                return len(self.data) >= 5 and frame_type != 5 and pkt_type == 0
            codec_id = b0 & 0x0F
            return codec_id in (7, 12) and self.data[1] == 0
        if self.is_audio and len(self.data) >= 2:
            b0 = self.data[0]
            sound_fmt = b0 >> 4
            if sound_fmt == 10:
                return self.data[1] == 0
            if sound_fmt == 9:  # Enhanced audio ExAudioTagHeader: pkt_type 0 = SequenceStart
                return (b0 & 0x0F) == 0
        return False

    @property
    def is_keyframe(self) -> bool:
        if (
            not self.is_video
            or not self.data
            or self.is_sequence_header
            or self.is_ignorable_video_info
        ):
            return False
        b0 = self.data[0]
        if b0 & 0x80:
            frame_type = (b0 & 0x70) >> 4
            pkt_type = b0 & 0x0F
            return frame_type == 1 and pkt_type in (1, 3)
        return ((b0 >> 4) & 0x0F) == 1


class FlvParser:
    """Incremental parser turning a byte stream into FLV header + ``FlvTag`` objects."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.header: bytes | None = None

    def feed(self, chunk: bytes) -> list[FlvTag]:
        self._buf.extend(chunk)
        tags: list[FlvTag] = []
        if self.header is None:
            if len(self._buf) < FLV_HEADER_LEN:
                return tags
            if bytes(self._buf[:3]) != b"FLV":
                raise ValueError("not an FLV stream")
            self.header = bytes(self._buf[:FLV_HEADER_LEN])
            del self._buf[:FLV_HEADER_LEN]
        while len(self._buf) >= TAG_HEADER_LEN:
            size = int.from_bytes(self._buf[1:4], "big")
            total = TAG_HEADER_LEN + size + 4
            if len(self._buf) < total:
                break
            raw = bytes(self._buf[:total])
            del self._buf[:total]
            tags.append(
                FlvTag(
                    tag_type=raw[0] & 0x1F,
                    data=raw[TAG_HEADER_LEN : TAG_HEADER_LEN + size],
                    raw=raw,
                )
            )
        return tags


@dataclass(eq=False)
class _Client:
    queue: deque[tuple[float, bytes]] = field(default_factory=deque)
    event: asyncio.Event = field(default_factory=asyncio.Event)
    synced: bool = False
    closed: bool = False


class StreamHub:
    """Per-connection FLV fan-out hub for ``/ws/stream`` with keyframe sync & 2 s cap."""

    def __init__(
        self, *, max_buffer_sec: float = 2.0, now: Callable[[], float] = time.monotonic
    ) -> None:
        self._parser = FlvParser()
        self._header: bytes | None = None
        self._init_tags: dict[str, bytes] = {}
        self._init_data: dict[str, bytes] = {}
        self._clients: set[_Client] = set()
        self._max_buffer = max_buffer_sec
        self._now = now
        self.bytes_in = 0

    def reset(self) -> None:
        self._parser = FlvParser()
        self._header = None
        self._init_tags.clear()
        self._init_data.clear()
        self._close_active_clients()

    def _close_active_clients(self) -> None:
        for client in tuple(self._clients):
            client.queue.clear()
            client.synced = False
            client.closed = True
            client.event.set()

    @property
    def ready(self) -> bool:
        return self._header is not None

    @property
    def header(self) -> bytes | None:
        return self._header

    def feed(self, chunk: bytes) -> None:
        """Feed raw FLV bytes directly into the hub (parses via internal ``FlvParser``)."""
        tags = self._parser.feed(chunk)
        self.feed_parsed(self._parser.header, tags, raw_byte_count=len(chunk))

    def feed_parsed(
        self,
        header: bytes | None,
        tags: Sequence[FlvTag],
        *,
        raw_byte_count: int | None = None,
    ) -> None:
        """Feed already-parsed FLV header and tags so master writer & hub share one parser."""
        if header is not None and self._header is None:
            self._header = header
        if raw_byte_count is not None:
            self.bytes_in += raw_byte_count
        else:
            self.bytes_in += sum(len(t.raw) for t in tags)

        for tag in tags:
            if tag.is_ignorable_video_info:
                continue
            if tag.is_script and "script" not in self._init_tags:
                self._init_tags["script"] = tag.raw
            elif tag.is_sequence_header:
                seq_key = "video_seq" if tag.is_video else "audio_seq"
                prev_data = self._init_data.get(seq_key)
                self._init_data[seq_key] = tag.data
                self._init_tags[seq_key] = tag.with_timestamp(0).raw
                # Mid-stream encoder/camera switch (different SPS/PPS/AudioSpecificConfig):
                # close active clients cleanly so mpegts.js rebuilds MSE SourceBuffer with
                # the updated codec config instead of freezing on the last pre-switch frame.
                if prev_data is not None and prev_data != tag.data:
                    self._close_active_clients()
                    continue
            for client in tuple(self._clients):
                self._deliver(client, tag)

    def _deliver(self, client: _Client, tag: FlvTag) -> None:
        if client.closed or tag.is_script or tag.is_sequence_header or tag.is_ignorable_video_info:
            return
        if not client.synced:
            if not tag.is_keyframe:
                return
            client.synced = True
        now = self._now()
        client.queue.append((now, tag.raw))
        while client.queue and now - client.queue[0][0] > self._max_buffer:
            client.queue.popleft()
            client.synced = False  # dropped mid-GOP -> wait next keyframe
            client.queue.clear()
        client.event.set()

    def _init_blob(self) -> bytes:
        header = self._header or b""
        parts = [self._init_tags.get(k, b"") for k in ("script", "video_seq", "audio_seq")]
        return header + b"".join(parts)

    async def subscribe(self) -> AsyncIterator[bytes]:
        client = _Client()
        self._clients.add(client)
        sent_init = False
        try:
            while True:
                if not sent_init and self.ready:
                    blob = self._init_blob()
                    if blob:
                        sent_init = True
                        yield blob
                if client.queue:
                    _, data = client.queue.popleft()
                    yield data
                    continue
                if client.closed:
                    return
                client.event.clear()
                if client.closed:
                    return
                await client.event.wait()
        finally:
            self._clients.discard(client)

    @property
    def client_count(self) -> int:
        return len(self._clients)
