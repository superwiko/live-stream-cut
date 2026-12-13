"""Simulated live stream adapter for zero-network portrait/landscape verification (SPEC 1.3)."""

from __future__ import annotations

from typing import Literal
from urllib.parse import parse_qs, urlsplit

from app.services.adapters.base import (
    DiscoveredStream,
    IngestSource,
    Orientation,
    StreamMeta,
)
from app.services.media.ingest_pipe import SimStreamSpec


def _parse_int_param(qs: dict[str, list[str]], key: str) -> int | None:
    vals = qs.get(key)
    if not vals:
        return None
    try:
        parsed = int(vals[0])
        return parsed if parsed > 0 else None
    except ValueError:
        return None


def _parse_float_param(qs: dict[str, list[str]], key: str) -> float | None:
    vals = qs.get(key)
    if not vals:
        return None
    try:
        parsed = float(vals[0])
        return parsed if parsed > 0 else None
    except ValueError:
        return None


class SimAdapter:
    """Produces deterministic portrait / landscape / HEVC synthetic FLV streams via FFmpeg."""

    platform: str = "sim"

    def __init__(
        self,
        *,
        size_override: tuple[int, int] | None = None,
        fps_override: float | None = None,
        bitrate_kbps_override: int | None = None,
        duration_sec: float | None = None,
    ) -> None:
        self._size_override = size_override
        self._fps_override = fps_override
        self._bitrate_kbps_override = bitrate_kbps_override
        self._duration_sec = duration_sec
        self._ended = False

    def resolve_preset(
        self, room_ref: str
    ) -> tuple[str, str, int, int, float, Literal["h264", "hevc"], int]:
        """Resolve ``sim:*`` ref into ``(room_id, title, w, h, fps, codec, kbps)``."""
        raw = room_ref.strip()
        base_ref = raw
        qs: dict[str, list[str]] = {}
        if "?" in raw:
            parts = urlsplit(raw)
            base_ref = raw.split("?", 1)[0].strip()
            qs = parse_qs(parts.query)

        lower = base_ref.lower()
        is_landscape = "landscape" in lower
        is_hevc = "hevc" in lower or "h265" in lower
        video_codec: Literal["h264", "hevc"] = "hevc" if is_hevc else "h264"

        if is_landscape:
            width, height = 1920, 1080
            default_id = "sim:hevc_landscape" if is_hevc else "sim:landscape"
            label = "横屏"
        else:
            width, height = 1080, 1920
            default_id = "sim:hevc_portrait" if is_hevc else "sim:portrait"
            label = "竖屏"

        fps = 60.0
        bitrate_kbps = 2500

        # Allow lightweight size/fps overrides from constructor or query string (for fast tests)
        if self._size_override is not None:
            w_ov, h_ov = self._size_override
            if (is_landscape and h_ov > w_ov) or (not is_landscape and w_ov > h_ov):
                w_ov, h_ov = h_ov, w_ov
            width, height = w_ov, h_ov
        if self._fps_override is not None:
            fps = self._fps_override
        if self._bitrate_kbps_override is not None:
            bitrate_kbps = self._bitrate_kbps_override

        q_w = _parse_int_param(qs, "w")
        q_h = _parse_int_param(qs, "h")
        q_fps = _parse_float_param(qs, "fps")
        q_kbps = _parse_int_param(qs, "kbps")
        if q_w is not None:
            width = q_w
        if q_h is not None:
            height = q_h
        if q_fps is not None:
            fps = q_fps
        if q_kbps is not None:
            bitrate_kbps = q_kbps

        room_id = base_ref if base_ref else default_id
        codec_tag = "HEVC" if video_codec == "hevc" else "H264"
        title = f"模拟{label}直播间 ({width}×{height}@{fps:g} · {codec_tag})"
        return room_id, title, width, height, fps, video_codec, bitrate_kbps

    async def discover(self, room_ref: str) -> DiscoveredStream:
        self._ended = False
        room_id, title, width, height, fps, video_codec, bitrate_kbps = self.resolve_preset(
            room_ref
        )
        orientation: Orientation = "portrait" if height > width else "landscape"
        spec = SimStreamSpec(
            width=width,
            height=height,
            fps=fps,
            video_codec=video_codec,
            bitrate_kbps=bitrate_kbps,
            audio_freq_hz=520 if orientation == "portrait" else 440,
            duration_sec=self._duration_sec,
            realtime=True,
        )
        meta = StreamMeta(
            stream_url=f"sim://{room_id}",
            protocol="flv",
            quality_label="ORIGIN",
            headers={},
            coded_width=width,
            coded_height=height,
            rotation=0,
            display_width=width,
            display_height=height,
            orientation=orientation,
            fps=fps,
            video_codec=video_codec,
            audio_codec="aac",
            bitrate_bps=bitrate_kbps * 1000,
        )
        source = IngestSource(kind="sim", url=meta.stream_url, headers={}, sim_spec=spec)
        return DiscoveredStream(
            platform="sim",
            room_id=room_id,
            room_ref=room_ref.strip() or room_id,
            room_title=title,
            meta=meta,
            source=source,
            candidates_count=1,
            live_ended=False,
        )

    async def check_live_ended(self) -> bool:
        return self._ended

    async def close(self) -> None:
        self._ended = False
