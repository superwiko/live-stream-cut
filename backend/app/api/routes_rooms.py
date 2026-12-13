"""Saved rooms REST endpoints: GET / PATCH / DELETE /api/rooms (SPEC 5.1)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.repositories import rooms_repo
from app.schemas.models import RoomUpdateRequest, SavedRoomModel

router = APIRouter(prefix="/api/rooms", tags=["rooms"])


@router.get("", response_model=list[SavedRoomModel])
async def list_saved_rooms(request: Request) -> list[SavedRoomModel]:
    conn = request.app.state.db.conn
    rows = await rooms_repo.list_rooms(conn, include_archived=False)
    return [SavedRoomModel.model_validate(r) for r in rows]


@router.patch("/{room_id}", response_model=SavedRoomModel)
async def rename_saved_room(
    room_id: str,
    body: RoomUpdateRequest,
    request: Request,
) -> SavedRoomModel:
    conn = request.app.state.db.conn
    clock = request.app.state.clock
    updated = await rooms_repo.rename_room(conn, room_id, body.name, clock=clock)
    if updated is None:
        raise HTTPException(status_code=404, detail=f"未找到直播间 {room_id}")
    return SavedRoomModel.model_validate(updated)


@router.delete("/{room_id}")
async def delete_saved_room(room_id: str, request: Request) -> dict[str, bool]:
    conn = request.app.state.db.conn
    clock = request.app.state.clock
    ok = await rooms_repo.archive_room(conn, room_id, clock=clock)
    if not ok:
        raise HTTPException(status_code=404, detail=f"未找到直播间 {room_id}")
    return {"ok": True}
