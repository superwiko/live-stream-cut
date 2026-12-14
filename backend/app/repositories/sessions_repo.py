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
        "base_dir": (
            str(row["base_dir"])
            if "base_dir" in keys and row["base_dir"] is not None
            else ""
        ),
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
        "master_mp4_name": (
            str(row["master_mp4_name"])
            if "master_mp4_name" in keys and row["master_mp4_name"] is not None
            else None
        ),
        "master_export_status": (
            str(row["master_export_status"])
            if "master_export_status" in keys and row["master_export_status"] is not None
            else "idle"
        ),
        "master_export_error": (
            str(row["master_export_error"])
            if "master_export_error" in keys and row["master_export_error"] is not None
            else None
        ),
        "master_subtitle_status": (
            str(row["master_subtitle_status"])
            if "master_subtitle_status" in keys and row["master_subtitle_status"] is not None
            else "idle"
        ),
        "master_subtitle_srt_name": (
            str(row["master_subtitle_srt_name"])
            if "master_subtitle_srt_name" in keys and row["master_subtitle_srt_name"] is not None
            else None
        ),
        "master_subtitle_txt_name": (
            str(row["master_subtitle_txt_name"])
            if "master_subtitle_txt_name" in keys and row["master_subtitle_txt_name"] is not None
            else None
        ),
        "master_subtitle_json_name": (
            str(row["master_subtitle_json_name"])
            if "master_subtitle_json_name" in keys and row["master_subtitle_json_name"] is not None
            else None
        ),
        "master_subtitle_error": (
            str(row["master_subtitle_error"])
            if "master_subtitle_error" in keys and row["master_subtitle_error"] is not None
            else None
        ),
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
    base_dir: str = "",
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
              id, platform, room_id, room_ref, room_title, dir_rel_path, base_dir,
              orientation, width, height, coded_width, coded_height, rotation,
              fps, video_codec, audio_codec, quality_label, status,
              duration_ms, raw_purged, started_at, ended_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, ?, ?)
            """,
            (
                sid,
                platform,
                room_id,
                room_ref,
                room_title,
                dir_rel_path,
                base_dir,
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
    base_dir: str | None = None,
    master_mp4_name: str | None = None,
    clear_master_mp4_name: bool = False,
    master_export_status: str | None = None,
    master_export_error: str | None = None,
    clear_master_export_error: bool = False,
    master_subtitle_status: str | None = None,
    master_subtitle_srt_name: str | None = None,
    master_subtitle_txt_name: str | None = None,
    master_subtitle_json_name: str | None = None,
    clear_master_subtitle_files: bool = False,
    master_subtitle_error: str | None = None,
    clear_master_subtitle_error: bool = False,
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
    if base_dir is not None:
        fields.append("base_dir = ?")
        values.append(base_dir)
    if clear_master_mp4_name:
        fields.append("master_mp4_name = NULL")
    elif master_mp4_name is not None:
        fields.append("master_mp4_name = ?")
        values.append(master_mp4_name)
    if master_export_status is not None:
        fields.append("master_export_status = ?")
        values.append(master_export_status)
    if clear_master_export_error:
        fields.append("master_export_error = NULL")
    elif master_export_error is not None:
        fields.append("master_export_error = ?")
        values.append(master_export_error)
    if master_subtitle_status is not None:
        fields.append("master_subtitle_status = ?")
        values.append(master_subtitle_status)
    if clear_master_subtitle_files:
        fields.append("master_subtitle_srt_name = NULL")
        fields.append("master_subtitle_txt_name = NULL")
        fields.append("master_subtitle_json_name = NULL")
    else:
        if master_subtitle_srt_name is not None:
            fields.append("master_subtitle_srt_name = ?")
            values.append(master_subtitle_srt_name)
        if master_subtitle_txt_name is not None:
            fields.append("master_subtitle_txt_name = ?")
            values.append(master_subtitle_txt_name)
        if master_subtitle_json_name is not None:
            fields.append("master_subtitle_json_name = ?")
            values.append(master_subtitle_json_name)
    if clear_master_subtitle_error:
        fields.append("master_subtitle_error = NULL")
    elif master_subtitle_error is not None:
        fields.append("master_subtitle_error = ?")
        values.append(master_subtitle_error)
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


async def delete_session(conn: aiosqlite.Connection, session_id: str) -> bool:
    """Delete a ``record_sessions`` row (cascades to ``raw_parts`` and ``clips``)."""
    async with transaction(conn):
        cur = await conn.execute("DELETE FROM record_sessions WHERE id = ?", (session_id,))
        return cur.rowcount > 0


async def list_expired_raw_sessions(
    conn: aiosqlite.Connection,
    *,
    cutoff_iso: str,
) -> list[dict[str, Any]]:
    """Return completed sessions with unpurged raw files older than or equal to ``cutoff_iso``."""
    async with conn.execute(
        """
        SELECT s.*,
          (SELECT COUNT(*) FROM clips c WHERE c.session_id = s.id) AS clip_count,
          (SELECT COALESCE(SUM(p.size_bytes), 0) FROM raw_parts p WHERE p.session_id = s.id)
            AS raw_size_bytes,
          (SELECT COALESCE(SUM(c.size_bytes), 0) FROM clips c WHERE c.session_id = s.id)
            AS clips_size_bytes
        FROM record_sessions s
        WHERE s.status != 'recording'
          AND s.raw_purged = 0
          AND COALESCE(s.ended_at, s.updated_at, s.started_at) <= ?
        ORDER BY s.started_at ASC
        """,
        (cutoff_iso,),
    ) as cursor:
        rows = await cursor.fetchall()
    return [_session_row_to_dict(r) for r in rows]


async def recover_crashed_sessions(
    conn: aiosqlite.Connection,
    *,
    recordings_root: Path | None = None,
    clock: Clock | None = None,
) -> list[str]:
    """Mark leftover ``status='recording'`` sessions as ``crash_recovered`` on startup.

    Also refreshes ``raw_parts.size_bytes`` from disk (respecting ``base_dir`` when present)
    and resets any interrupted ``master_export_status='exporting'`` rows to ``failed``.
    Returns the list of recovered session IDs.
    """
    now_iso = format_utc_iso((clock or get_clock()).now())

    async with conn.execute(
        "SELECT id, dir_rel_path, base_dir FROM record_sessions WHERE status = 'recording'"
    ) as cursor:
        stale = await cursor.fetchall()

    recovered_ids: list[str] = []

    async with transaction(conn):
        await conn.execute(
            """
            UPDATE record_sessions
            SET master_export_status = 'failed',
                master_export_error = '进程重启，母带导出已中断，请重试',
                updated_at = ?
            WHERE master_export_status = 'exporting'
            """,
            (now_iso,),
        )
        await conn.execute(
            """
            UPDATE record_sessions
            SET master_subtitle_status = 'failed',
                master_subtitle_error = '服务重启导致字幕识别中断，请重试',
                updated_at = ?
            WHERE master_subtitle_status IN ('queued', 'running')
            """,
            (now_iso,),
        )
        await conn.execute(
            """
            UPDATE clips
            SET subtitle_status = 'failed',
                subtitle_error = '服务重启导致字幕识别中断，请重试',
                updated_at = ?
            WHERE subtitle_status IN ('queued', 'running')
            """,
            (now_iso,),
        )

        for row in stale:
            sid = str(row["id"])
            dir_rel = str(row["dir_rel_path"])
            row_base = str(row["base_dir"] or "").strip()
            effective_root = Path(row_base).expanduser() if row_base else recordings_root
            recovered_ids.append(sid)

            if effective_root is not None and dir_rel:
                raw_dir = effective_root / dir_rel / "raw"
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
