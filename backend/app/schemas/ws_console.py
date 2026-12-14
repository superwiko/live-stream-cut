"""WebSocket /ws/console incremental event payload schemas (SPEC 5.2)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

from app.schemas.models import (
    ClipModel,
    ConnectionState,
    MarkModel,
    MasterExportStatus,
    RecordState,
    StreamMetaModel,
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


def frame_data(model: BaseModel) -> dict[str, Any]:
    """Serialize a Pydantic event model into a JSON-safe dict for EventBus.publish()."""
    return model.model_dump(mode="json")
