"""WebSocket /ws/console incremental event payload schemas (SPEC 5.2)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

from app.schemas.models import (
    AsrModelStatusModel,
    BrowserInstallStatusModel,
    ClipModel,
    ConnectionState,
    MarkModel,
    MasterExportStatus,
    RecordState,
    StreamMetaModel,
    SubtitleStatus,
    SubtitleTargetKind,
)


class SessionStateEvent(BaseModel):
    connection_state: ConnectionState
    record_state: RecordState
    platform: str = "douyin"
    room_id: str | None = None
    room_ref: str | None = None
    room_title: str = ""
    session_id: str | None = None
    stream: StreamMetaModel | None = None
    last_error: str | None = None


class RecordTickEvent(BaseModel):
    elapsed_ms: int
    cursor_ms: int
    current_segment_ms: int
    bitrate_bps: int
    disk_free_gb: float


class MarkAddedEvent(BaseModel):
    mark: MarkModel
    cursor_ms: int


class MarkRemovedEvent(BaseModel):
    session_id: str
    mark_id: str


class ClipUpdatedEvent(BaseModel):
    clip: ClipModel


class AlertEvent(BaseModel):
    id: str
    level: Literal["info", "warning", "error"] = "info"
    kind: str
    message: str
    active: bool = True


class SessionMasterUpdatedEvent(BaseModel):
    session_id: str
    master_export_status: MasterExportStatus
    master_mp4_name: str | None = None
    master_export_error: str | None = None


class SubtitleUpdatedEvent(BaseModel):
    target_kind: SubtitleTargetKind
    target_id: str
    session_id: str
    subtitle_status: SubtitleStatus
    subtitle_srt_name: str | None = None
    subtitle_txt_name: str | None = None
    subtitle_json_name: str | None = None
    subtitle_error: str | None = None


class ModelDownloadUpdatedEvent(AsrModelStatusModel):
    """Payload for `/ws/console` `model_download_updated` incremental events."""


class BrowserInstallUpdatedEvent(BrowserInstallStatusModel):
    """Payload for `/ws/console` `browser_install_updated` incremental events."""


def frame_data(model: BaseModel) -> dict[str, Any]:
    """Serialize a Pydantic event model into a JSON-safe dict for EventBus.publish()."""
    return model.model_dump(mode="json")
