"""Clips repository (SPEC 3: ``clips``)."""

from __future__ import annotations

from typing import Any

import aiosqlite

from app.core.clock import Clock, format_utc_iso, get_clock
from app.core.ids import new_id
from app.db.database import transaction


def _clip_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": str(row["id"]),
        "session_id": str(row["session_id"]),
        "seq_no": int(row["seq_no"]),
        "title": str(row["title"]),
        "start_ms": int(row["start_ms"]),
        "end_ms": int(row["end_ms"]),
        "duration_ms": int(row["duration_ms"]),
        "actual_start_ms": (
            int(row["actual_start_ms"]) if row["actual_start_ms"] is not None else None
        ),
        "actual_end_ms": int(row["actual_end_ms"]) if row["actual_end_ms"] is not None else None,
        "mode": str(row["mode"]),
        "has_gap": bool(row["has_gap"]),
        "gap_ms": int(row["gap_ms"]),
        "file_name": str(row["file_name"]),
        "thumb_name": str(row["thumb_name"]) if row["thumb_name"] is not None else None,
        "size_bytes": int(row["size_bytes"]),
        "status": str(row["status"]),
        "error": str(row["error"]) if row["error"] is not None else None,
        "subtitle_status": (
            str(row["subtitle_status"])
            if "subtitle_status" in keys and row["subtitle_status"] is not None
            else "idle"
        ),
        "subtitle_srt_name": (
            str(row["subtitle_srt_name"])
            if "subtitle_srt_name" in keys and row["subtitle_srt_name"] is not None
            else None
        ),
        "subtitle_txt_name": (
            str(row["subtitle_txt_name"])
            if "subtitle_txt_name" in keys and row["subtitle_txt_name"] is not None
            else None
        ),
        "subtitle_json_name": (
            str(row["subtitle_json_name"])
            if "subtitle_json_name" in keys and row["subtitle_json_name"] is not None
            else None
        ),
        "subtitle_error": (
            str(row["subtitle_error"])
            if "subtitle_error" in keys and row["subtitle_error"] is not None
            else None
        ),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


async def next_seq_no(conn: aiosqlite.Connection, session_id: str) -> int:
    async with conn.execute(
        "SELECT COALESCE(MAX(seq_no), 0) + 1 FROM clips WHERE session_id = ?",
        (session_id,),
    ) as cursor:
        row = await cursor.fetchone()
    return int(row[0]) if row is not None else 1


async def create_clip(
    conn: aiosqlite.Connection,
    *,
    session_id: str,
    seq_no: int,
    start_ms: int,
    end_ms: int,
    file_name: str,
    mode: str = "copy",
    title: str = "",
    has_gap: bool = False,
    gap_ms: int = 0,
    thumb_name: str | None = None,
    status: str = "queued",
    clip_id: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Insert a new clip row."""
    cid = clip_id or new_id("clp")
    now_iso = format_utc_iso((clock or get_clock()).now())
    duration_ms = max(0, int(end_ms) - int(start_ms))
    async with transaction(conn):
        await conn.execute(
            """
            INSERT INTO clips (
              id, session_id, seq_no, title, start_ms, end_ms, duration_ms,
              actual_start_ms, actual_end_ms, mode, has_gap, gap_ms,
              file_name, thumb_name, size_bytes, status, error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?)
            """,
            (
                cid,
                session_id,
                int(seq_no),
                title.strip(),
                max(0, int(start_ms)),
                max(0, int(end_ms)),
                duration_ms,
                mode,
                1 if has_gap else 0,
                max(0, int(gap_ms)),
                file_name,
                thumb_name,
                status,
                now_iso,
                now_iso,
            ),
        )
    clip = await get_clip(conn, cid)
    assert clip is not None
    return clip


async def get_clip(conn: aiosqlite.Connection, clip_id: str) -> dict[str, Any] | None:
    async with conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)) as cursor:
        row = await cursor.fetchone()
    return _clip_row_to_dict(row) if row is not None else None


async def list_clips(conn: aiosqlite.Connection, session_id: str) -> list[dict[str, Any]]:
    async with conn.execute(
        "SELECT * FROM clips WHERE session_id = ? ORDER BY seq_no DESC",
        (session_id,),
    ) as cursor:
        rows = await cursor.fetchall()
    return [_clip_row_to_dict(r) for r in rows]


async def update_clip(
    conn: aiosqlite.Connection,
    clip_id: str,
    *,
    title: str | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    actual_start_ms: int | None = None,
    actual_end_ms: int | None = None,
    mode: str | None = None,
    has_gap: bool | None = None,
    gap_ms: int | None = None,
    file_name: str | None = None,
    thumb_name: str | None = None,
    size_bytes: int | None = None,
    status: str | None = None,
    error: str | None = None,
    clear_error: bool = False,
    subtitle_status: str | None = None,
    subtitle_srt_name: str | None = None,
    subtitle_txt_name: str | None = None,
    subtitle_json_name: str | None = None,
    clear_subtitle_files: bool = False,
    subtitle_error: str | None = None,
    clear_subtitle_error: bool = False,
    clock: Clock | None = None,
) -> dict[str, Any] | None:
    """Partially update a clip row."""
    fields: list[str] = []
    values: list[Any] = []
    if title is not None:
        fields.append("title = ?")
        values.append(title.strip())
    if start_ms is not None:
        fields.append("start_ms = ?")
        values.append(max(0, int(start_ms)))
    if end_ms is not None:
        fields.append("end_ms = ?")
        values.append(max(0, int(end_ms)))
    if start_ms is not None and end_ms is not None:
        fields.append("duration_ms = ?")
        values.append(max(0, int(end_ms) - int(start_ms)))
    if actual_start_ms is not None:
        fields.append("actual_start_ms = ?")
        values.append(max(0, int(actual_start_ms)))
    if actual_end_ms is not None:
        fields.append("actual_end_ms = ?")
        values.append(max(0, int(actual_end_ms)))
    if mode is not None:
        fields.append("mode = ?")
        values.append(mode)
    if has_gap is not None:
        fields.append("has_gap = ?")
        values.append(1 if has_gap else 0)
    if gap_ms is not None:
        fields.append("gap_ms = ?")
        values.append(max(0, int(gap_ms)))
    if file_name is not None:
        fields.append("file_name = ?")
        values.append(file_name)
    if thumb_name is not None:
        fields.append("thumb_name = ?")
        values.append(thumb_name)
    if size_bytes is not None:
        fields.append("size_bytes = ?")
        values.append(max(0, int(size_bytes)))
    if status is not None:
        fields.append("status = ?")
        values.append(status)
    if clear_error:
        fields.append("error = NULL")
    elif error is not None:
        fields.append("error = ?")
        values.append(error)
    if subtitle_status is not None:
        fields.append("subtitle_status = ?")
        values.append(subtitle_status)
    if clear_subtitle_files:
        fields.append("subtitle_srt_name = NULL")
        fields.append("subtitle_txt_name = NULL")
        fields.append("subtitle_json_name = NULL")
    else:
        if subtitle_srt_name is not None:
            fields.append("subtitle_srt_name = ?")
            values.append(subtitle_srt_name)
        if subtitle_txt_name is not None:
            fields.append("subtitle_txt_name = ?")
            values.append(subtitle_txt_name)
        if subtitle_json_name is not None:
            fields.append("subtitle_json_name = ?")
            values.append(subtitle_json_name)
    if clear_subtitle_error:
        fields.append("subtitle_error = NULL")
    elif subtitle_error is not None:
        fields.append("subtitle_error = ?")
        values.append(subtitle_error)
    if not fields:
        return await get_clip(conn, clip_id)

    now_iso = format_utc_iso((clock or get_clock()).now())
    fields.append("updated_at = ?")
    values.append(now_iso)
    values.append(clip_id)

    async with transaction(conn):
        cur = await conn.execute(
            f"UPDATE clips SET {', '.join(fields)} WHERE id = ?",
            values,
        )
        if cur.rowcount == 0:
            return None
    return await get_clip(conn, clip_id)


async def delete_clip(conn: aiosqlite.Connection, clip_id: str) -> bool:
    async with transaction(conn):
        cur = await conn.execute("DELETE FROM clips WHERE id = ?", (clip_id,))
        return cur.rowcount > 0
