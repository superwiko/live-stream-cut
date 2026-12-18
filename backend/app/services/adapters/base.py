"""Platform adapter protocol and core stream discovery data structures (SPEC 4.1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

from app.schemas.models import StreamMetaModel
from app.services.media.ingest_pipe import SimStreamSpec

ProtocolKind = Literal["flv", "hls"]
Orientation = Literal["portrait", "landscape"]


class StreamDiscoveryError(RuntimeError):
    """Raised when a platform adapter cannot lock onto a playable live stream."""


class LiveEndedError(StreamDiscoveryError):
    """Raised when the target live room has already ended."""


@dataclass(frozen=True)
class StreamCandidate:
    """One candidate pull stream extracted from platform APIs, SSR, or network sniffing."""

    url: str
    protocol: ProtocolKind
    quality_key: str  # 'origin' | 'uhd' | 'full_hd1' | 'hd1' | 'sd1' | 'ld' | 'sniffed'
    declared_width: int | None = None
    declared_height: int | None = None
    declared_fps: float | None = None
    declared_bitrate: int | None = None
    vcodec_hint: str | None = None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class StreamMeta:
    """Verified stream metadata produced by ffprobe or synthetic adapter."""

    stream_url: str
    protocol: ProtocolKind
    quality_label: str
    headers: dict[str, str]
    coded_width: int
    coded_height: int
    rotation: int  # 0 | 90 | 180 | 270
    display_width: int
    display_height: int
    orientation: Orientation
    fps: float
    video_codec: str  # 'h264' | 'hevc' | ...
    audio_codec: str
    bitrate_bps: int

    def to_model(self) -> StreamMetaModel:
        """Convert to public Pydantic schema (strips sensitive request headers)."""
        return StreamMetaModel(
            stream_url=self.stream_url,
            protocol=self.protocol,
            quality_label=self.quality_label,
            coded_width=self.coded_width,
            coded_height=self.coded_height,
            rotation=self.rotation,
            display_width=self.display_width,
            display_height=self.display_height,
            orientation=self.orientation,
            fps=self.fps,
            video_codec=self.video_codec,
            audio_codec=self.audio_codec,
            bitrate_bps=self.bitrate_bps,
        )


@dataclass(frozen=True)
class IngestSource:
    """Concrete ingest target consumed by ``IngestPipe``."""

    kind: Literal["url", "sim"]
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    sim_spec: SimStreamSpec | None = None


@dataclass(frozen=True)
class DiscoveredStream:
    """Complete result returned by ``PlatformAdapter.discover()``."""

    platform: str
    room_id: str
    room_ref: str
    room_title: str
    meta: StreamMeta
    source: IngestSource
    anchor_name: str = ""
    candidates_count: int = 1
    live_ended: bool = False


class PlatformAdapter(Protocol):
    """Unified interface for live stream discovery across platforms and sim mode."""

    platform: str

    async def discover(self, room_ref: str) -> DiscoveredStream:
        """Discover and lock onto the highest-quality live stream for ``room_ref``."""
        ...

    async def check_live_ended(self) -> bool:
        """Check whether the currently observed room shows an end-of-live indicator."""
        ...

    async def close(self) -> None:
        """Release any underlying browser/network resources held by this adapter."""
        ...
