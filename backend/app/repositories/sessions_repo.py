"""Record sessions and raw master parts repository (SPEC 3)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import aiosqlite

from app.core.clock import Clock, format_utc_iso, get_clock
from app.core.ids import new_id
from app.db.database import transaction


def _session_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    keys = row.keys()
    item: dict[str, Any] = {
        "id": str(row["id"]),
        "platform": str(row["platform"]),
        "room_id": str(row["room_id"]),
        "room_ref": str(row["room_ref"]),
        "room_title": str(row["room_title"]),
        "dir_rel_path": str(row["dir_rel_path"]),
        "orientation": str(row["orientation"]),
        "width": int(row["width"]),
        "height": int(row["height"]),
        "coded_width": int(row["coded_width"]),
        "coded_height": int(row["coded_height"]),
        "rotation": int(row["rotation"]),
        "fps": float(row["fps"]),
        "video_codec": str(row["video_codec"]),
        "audio_codec": str(row["audio_codec"]),
        "quality_label": str(row["quality_label"]),
        "status": str(row["status"]),
        "duration_ms": int(row["duration_ms"]),
        "raw_purged": bool(row["raw_purged"]),
        "started_at": str(row["started_at"]),
        "ended_at": str(row["ended_at"]) if row["ended_at"] is not None else None,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }
    if "clip_count" in keys:
        item["clip_count"] = int(row["clip_count"] or 0)
    if "raw_size_bytes" in keys:
        item["raw_size_bytes"] = int(row["raw_size_bytes"] or 0)
    if "clips_size_bytes" in keys:
        item["clips_size_bytes"] = int(row["clips_size_bytes"] or 0)
    return item


def _part_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    try:
        keyframes = json.loads(str(row["keyframes_json"]))
        if not isinstance(keyframes, list):
            keyframes = []
    except json.JSONDecodeError:
        keyframes = []
    return {
        "id": str(row["id"]),
        "session_id": str(row["session_id"]),
        "part_index": int(row["part_index"]),
        "file_name": str(row["file_name"]),
        "logical_start_ms": int(row["logical_start_ms"]),
        "logical_end_ms": int(row["logical_end_ms"]),
        "duration_ms": int(row["duration_ms"]),
        "gap_before_ms": int(row["gap_before_ms"]),
        "size_bytes": int(row["size_bytes"]),
        "keyframes_ms": [int(x) for x in keyframes],
        "created_at": str(row["created_at"]),
    }


async def create_session(
    conn: aiosqlite.Connection,
    *,
    session_id: str | None = None,
    platform: str = "douyin",
    room_id: str,
    room_ref: str,
    room_title: str,
    dir_rel_path: str,
    orientation: str,
    width: int,
    height: int,
    coded_width: int,
    coded_height: int,
    rotation: int = 0,
    fps: float = 0.0,
    video_codec: str = "",
    audio_codec: str = "",
    quality_label: str = "",
    status: str = "recording",
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Insert a new ``record_sessions`` row."""
    sid = session_id or new_id("ses")
    now_iso = format_utc_iso((clock or get_clock()).now())
    async with transaction(conn):
        await conn.execute(
            """
            INSERT INTO record_sessions (
              id, platform, room_id, room_ref, room_title, dir_rel_path,
              orientation, width, height, coded_width, coded_height, rotation,
              fps, video_codec, audio_codec, quality_label, status,
              duration_ms, raw_purged, started_at, ended_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, ?, ?)
            """,
            (
                sid,
                platform,
                room_id,
                room_ref,
                room_title,
                dir_rel_path,
                orientation,
                width,
                height,
                coded_width,
                coded_height,
                rotation,
                fps,
                video_codec,
                audio_codec,
                quality_label,
                status,
                now_iso,
                now_iso,
                now_iso,
            ),
        )
    row = await get_session(conn, sid)
    assert row is not None
    return row


async def get_session(conn: aiosqlite.Connection, session_id: str) -> dict[str, Any] | None:
    """Fetch one session with aggregate clip count and sizes."""
    async with conn.execute(
        """
        SELECT s.*,
          (SELECT COUNT(*) FROM clips c WHERE c.session_id = s.id) AS clip_count,
          (SELECT COALESCE(SUM(p.size_bytes), 0) FROM raw_parts p WHERE p.session_id = s.id)
            AS raw_size_bytes,
          (SELECT COALESCE(SUM(c.size_bytes), 0) FROM clips c WHERE c.session_id = s.id)
            AS clips_size_bytes
        FROM record_sessions s
        WHERE s.id = ?
        """,
        (session_id,),
    ) as cursor:
        row = await cursor.fetchone()
    return _session_row_to_dict(row) if row is not None else None


async def list_sessions(
    conn: aiosqlite.Connection,
    *,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List sessions ordered by ``started_at DESC`` with aggregate clip & raw sizes."""
    async with conn.execute(
        """
        SELECT s.*,
          (SELECT COUNT(*) FROM clips c WHERE c.session_id = s.id) AS clip_count,
          (SELECT COALESCE(SUM(p.size_bytes), 0) FROM raw_parts p WHERE p.session_id = s.id)
            AS raw_size_bytes,
          (SELECT COALESCE(SUM(c.size_bytes), 0) FROM clips c WHERE c.session_id = s.id)
            AS clips_size_bytes
        FROM record_sessions s
        ORDER BY s.started_at DESC, s.id DESC
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    ) as cursor:
        rows = await cursor.fetchall()
    return [_session_row_to_dict(r) for r in rows]


async def update_session(
    conn: aiosqlite.Connection,
    session_id: str,
    *,
    status: str | None = None,
    duration_ms: int | None = None,
    raw_purged: bool | None = None,
    ended_at: str | None = None,
    room_title: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any] | None:
    """Partially update a ``record_sessions`` row."""
    fields: list[str] = []
    values: list[Any] = []
    if status is not None:
        fields.append("status = ?")
        values.append(status)
    if duration_ms is not None:
        fields.append("duration_ms = ?")
        values.append(max(0, int(duration_ms)))
    if raw_purged is not None:
        fields.append("raw_purged = ?")
        values.append(1 if raw_purged else 0)
    if ended_at is not None:
        fields.append("ended_at = ?")
        values.append(ended_at)
    if room_title is not None:
        fields.append("room_title = ?")
        values.append(room_title)
    if not fields:
        return await get_session(conn, session_id)

    now_iso = format_utc_iso((clock or get_clock()).now())
    fields.append("updated_at = ?")
    values.append(now_iso)
    values.append(session_id)

    async with transaction(conn):
        cur = await conn.execute(
            f"UPDATE record_sessions SET {', '.join(fields)} WHERE id = ?",
            values,
        )
        if cur.rowcount == 0:
            return None
    return await get_session(conn, session_id)


async def create_raw_part(
    conn: aiosqlite.Connection,
    *,
    session_id: str,
    part_index: int,
    file_name: str,
    logical_start_ms: int,
    gap_before_ms: int = 0,
    part_id: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Create a ``raw_parts`` record for a recording segment."""
    pid = part_id or new_id("part")
    now_iso = format_utc_iso((clock or get_clock()).now())
    async with transaction(conn):
        await conn.execute(
            """
            INSERT INTO raw_parts (
              id, session_id, part_index, file_name,
              logical_start_ms, logical_end_ms, duration_ms,
              gap_before_ms, size_bytes, keyframes_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, 0, '[]', ?)
            """,
            (
                pid,
                session_id,
                part_index,
                file_name,
                max(0, int(logical_start_ms)),
                max(0, int(logical_start_ms)),
                max(0, int(gap_before_ms)),
                now_iso,
            ),
        )
    part = await get_raw_part(conn, pid)
    assert part is not None
    return part


async def get_raw_part(conn: aiosqlite.Connection, part_id: str) -> dict[str, Any] | None:
    async with conn.execute("SELECT * FROM raw_parts WHERE id = ?", (part_id,)) as cursor:
        row = await cursor.fetchone()
    return _part_row_to_dict(row) if row is not None else None


async def list_raw_parts(conn: aiosqlite.Connection, session_id: str) -> list[dict[str, Any]]:
    async with conn.execute(
        "SELECT * FROM raw_parts WHERE session_id = ? ORDER BY part_index ASC",
        (session_id,),
    ) as cursor:
        rows = await cursor.fetchall()
    return [_part_row_to_dict(r) for r in rows]


async def update_raw_part(
    conn: aiosqlite.Connection,
    part_id: str,
    *,
    logical_end_ms: int | None = None,
    duration_ms: int | None = None,
    size_bytes: int | None = None,
    keyframes_ms: Sequence[int] | None = None,
) -> dict[str, Any] | None:
    """Update metrics and keyframe index of an existing raw master part."""
    fields: list[str] = []
    values: list[Any] = []
    if logical_end_ms is not None:
        fields.append("logical_end_ms = ?")
        values.append(max(0, int(logical_end_ms)))
    if duration_ms is not None:
        fields.append("duration_ms = ?")
        values.append(max(0, int(duration_ms)))
    if size_bytes is not None:
        fields.append("size_bytes = ?")
        values.append(max(0, int(size_bytes)))
    if keyframes_ms is not None:
        fields.append("keyframes_json = ?")
        values.append(json.dumps([int(x) for x in keyframes_ms]))
    if not fields:
        return await get_raw_part(conn, part_id)

    values.append(part_id)
    async with transaction(conn):
        cur = await conn.execute(
            f"UPDATE raw_parts SET {', '.join(fields)} WHERE id = ?",
            values,
        )
        if cur.rowcount == 0:
            return None
    return await get_raw_part(conn, part_id)


async def recover_crashed_sessions(
    conn: aiosqlite.Connection,
    *,
    recordings_root: Path | None = None,
    clock: Clock | None = None,
) -> list[str]:
    """Mark leftover ``status='recording'`` sessions as ``crash_recovered`` on startup.

    Also refreshes ``raw_parts.size_bytes`` from disk when ``recordings_root`` is provided.
    Returns the list of recovered session IDs.
    """
    async with conn.execute(
        "SELECT id, dir_rel_path FROM record_sessions WHERE status = 'recording'"
    ) as cursor:
        stale = await cursor.fetchall()
    if not stale:
        return []

    now_iso = format_utc_iso((clock or get_clock()).now())
    recovered_ids: list[str] = []

    async with transaction(conn):
        for row in stale:
            sid = str(row["id"])
            dir_rel = str(row["dir_rel_path"])
            recovered_ids.append(sid)

            if recordings_root is not None and dir_rel:
                raw_dir = recordings_root / dir_rel / "raw"
                if raw_dir.is_dir():
                    async with conn.execute(
                        "SELECT id, file_name FROM raw_parts WHERE session_id = ?",
                        (sid,),
                    ) as pcur:
                        parts = await pcur.fetchall()
                    for part in parts:
                        fpath = raw_dir / str(part["file_name"])
                        if fpath.is_file():
                            size = fpath.stat().st_size
                            await conn.execute(
                                "UPDATE raw_parts SET size_bytes = ? WHERE id = ?",
                                (size, str(part["id"])),
                            )

            await conn.execute(
                """
                UPDATE record_sessions
                SET status = 'crash_recovered',
                    ended_at = COALESCE(ended_at, ?),
                    updated_at = ?
                WHERE id = ?
                """,
                (now_iso, now_iso, sid),
            )

    return recovered_ids
