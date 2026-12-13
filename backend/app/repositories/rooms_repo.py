"""Saved rooms repository (SPEC 3: ``saved_rooms``)."""

from __future__ import annotations

from typing import Any

import aiosqlite

from app.core.clock import Clock, format_utc_iso, get_clock
from app.db.database import transaction


def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "room_id": str(row["room_id"]),
        "platform": str(row["platform"]),
        "room_ref": str(row["room_ref"]),
        "name": str(row["name"]),
        "archived": bool(row["archived"]),
        "last_used_at": str(row["last_used_at"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


async def list_rooms(
    conn: aiosqlite.Connection,
    *,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    """List saved rooms ordered by ``last_used_at DESC``."""
    sql = "SELECT * FROM saved_rooms"
    if not include_archived:
        sql += " WHERE archived = 0"
    sql += " ORDER BY last_used_at DESC, created_at DESC"
    async with conn.execute(sql) as cursor:
        rows = await cursor.fetchall()
    return [_row_to_dict(r) for r in rows]


async def get_room(conn: aiosqlite.Connection, room_id: str) -> dict[str, Any] | None:
    """Fetch a single saved room by canonical ``room_id``."""
    async with conn.execute(
        "SELECT * FROM saved_rooms WHERE room_id = ?", (room_id,)
    ) as cursor:
        row = await cursor.fetchone()
    return _row_to_dict(row) if row is not None else None


async def upsert_room(
    conn: aiosqlite.Connection,
    *,
    room_id: str,
    room_ref: str,
    name: str = "",
    platform: str = "douyin",
    overwrite_name: bool = False,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Insert or update a saved room, refreshing ``last_used_at`` and unarchiving it."""
    now_iso = format_utc_iso((clock or get_clock()).now())
    clean_name = name.strip()
    async with transaction(conn):
        async with conn.execute(
            "SELECT * FROM saved_rooms WHERE room_id = ?", (room_id,)
        ) as cursor:
            existing = await cursor.fetchone()
        if existing is None:
            await conn.execute(
                """
                INSERT INTO saved_rooms (
                  room_id, platform, room_ref, name, archived,
                  last_used_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (room_id, platform, room_ref, clean_name, now_iso, now_iso, now_iso),
            )
        else:
            existing_name = str(existing["name"] or "").strip()
            final_name = (
                clean_name
                if (overwrite_name and clean_name) or (not existing_name and clean_name)
                else existing_name
            )
            await conn.execute(
                """
                UPDATE saved_rooms
                SET platform = ?, room_ref = ?, name = ?, archived = 0,
                    last_used_at = ?, updated_at = ?
                WHERE room_id = ?
                """,
                (platform, room_ref, final_name, now_iso, now_iso, room_id),
            )
    room = await get_room(conn, room_id)
    assert room is not None
    return room


async def rename_room(
    conn: aiosqlite.Connection,
    room_id: str,
    name: str,
    *,
    clock: Clock | None = None,
) -> dict[str, Any] | None:
    """Update the fixed display name of a saved room."""
    now_iso = format_utc_iso((clock or get_clock()).now())
    async with transaction(conn):
        cur = await conn.execute(
            "UPDATE saved_rooms SET name = ?, updated_at = ? WHERE room_id = ?",
            (name.strip(), now_iso, room_id),
        )
        if cur.rowcount == 0:
            return None
    return await get_room(conn, room_id)


async def archive_room(
    conn: aiosqlite.Connection,
    room_id: str,
    *,
    clock: Clock | None = None,
) -> bool:
    """Soft-delete (archive) a saved room."""
    now_iso = format_utc_iso((clock or get_clock()).now())
    async with transaction(conn):
        cur = await conn.execute(
            "UPDATE saved_rooms SET archived = 1, updated_at = ? WHERE room_id = ?",
            (now_iso, room_id),
        )
        return cur.rowcount > 0
