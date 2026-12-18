"""Record sessions and raw master parts repository (SPEC 3)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import aiosqlite

from app.core.clock import Clock, format_utc_iso, get_clock
from app.core.ids import new_id
from app.db.database import transaction
from app.services.media.flv import FLV_HEADER_LEN, TAG_HEADER_LEN, FlvTag

log = logging.getLogger("sessions_repo")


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


def _mark_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "session_id": str(row["session_id"]),
        "kind": str(row["kind"]),
        "ts_ms": int(row["ts_ms"]),
        "clip_id": str(row["clip_id"]) if row["clip_id"] is not None else None,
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
    """Delete a ``record_sessions`` row (cascades to raw parts, clips, and marks)."""
    async with transaction(conn):
        cur = await conn.execute("DELETE FROM record_sessions WHERE id = ?", (session_id,))
        return cur.rowcount > 0


async def list_session_marks(
    conn: aiosqlite.Connection,
    session_id: str,
) -> list[dict[str, Any]]:
    """List persisted marks for ``session_id`` ordered by ``ts_ms ASC, created_at ASC``."""
    async with conn.execute(
        """
        SELECT * FROM session_marks
        WHERE session_id = ?
        ORDER BY ts_ms ASC, created_at ASC, id ASC
        """,
        (session_id,),
    ) as cursor:
        rows = await cursor.fetchall()
    return [_mark_row_to_dict(r) for r in rows]


async def get_session_mark(
    conn: aiosqlite.Connection,
    mark_id: str,
) -> dict[str, Any] | None:
    """Fetch a single persisted session mark by ID."""
    async with conn.execute("SELECT * FROM session_marks WHERE id = ?", (mark_id,)) as cursor:
        row = await cursor.fetchone()
    return _mark_row_to_dict(row) if row is not None else None


async def create_session_mark(
    conn: aiosqlite.Connection,
    *,
    session_id: str,
    kind: str,
    ts_ms: int,
    clip_id: str | None = None,
    mark_id: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Insert a persisted ``session_marks`` row."""
    mid = mark_id or new_id("mrk")
    now_iso = format_utc_iso((clock or get_clock()).now(), with_ms=True)
    clamped_ts = max(0, int(ts_ms))
    async with transaction(conn):
        await conn.execute(
            """
            INSERT INTO session_marks (
              id, session_id, kind, ts_ms, clip_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (mid, session_id, kind, clamped_ts, clip_id, now_iso),
        )
    mark = await get_session_mark(conn, mid)
    assert mark is not None
    return mark


async def delete_session_mark(
    conn: aiosqlite.Connection,
    session_id: str,
    mark_id: str,
) -> bool:
    """Delete a ``session_marks`` row scoped to ``session_id``."""
    async with transaction(conn):
        cur = await conn.execute(
            "DELETE FROM session_marks WHERE id = ? AND session_id = ?",
            (mark_id, session_id),
        )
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


def _scan_flv_file(path: Path) -> tuple[int, int, list[int]]:
    """Lightweight O(1)-RAM FLV tag scan returning ``(duration_ms, file_size, keyframes_ms)``."""
    try:
        file_size = path.stat().st_size
    except OSError:
        return 0, 0, []
    if file_size < FLV_HEADER_LEN:
        return 0, file_size, []

    max_ts_ms = 0
    keyframes_ms: list[int] = []
    try:
        with path.open("rb") as fh:
            file_header = fh.read(FLV_HEADER_LEN)
            if len(file_header) < FLV_HEADER_LEN or file_header[:3] != b"FLV":
                return 0, file_size, []

            offset = FLV_HEADER_LEN
            while offset + TAG_HEADER_LEN <= file_size:
                tag_hdr = fh.read(TAG_HEADER_LEN)
                if len(tag_hdr) < TAG_HEADER_LEN:
                    break
                tag_type = tag_hdr[0] & 0x1F
                data_size = int.from_bytes(tag_hdr[1:4], "big")
                tag_end = offset + TAG_HEADER_LEN + data_size + 4
                if tag_end > file_size:
                    # Truncated final tag from unclean process crash — stop cleanly
                    break
                ts_ms = (tag_hdr[7] << 24) | int.from_bytes(tag_hdr[4:7], "big")

                if tag_type == 9 and data_size >= 1:
                    prefix = fh.read(min(data_size, 5))
                    tag = FlvTag(tag_type=9, data=prefix, raw=tag_hdr)
                    if not tag.is_ignorable_video_info and not tag.is_sequence_header:
                        if ts_ms > max_ts_ms:
                            max_ts_ms = ts_ms
                        if tag.is_keyframe and (not keyframes_ms or ts_ms > keyframes_ms[-1]):
                            keyframes_ms.append(ts_ms)
                elif tag_type == 8 and data_size >= 2:
                    prefix = fh.read(min(data_size, 2))
                    tag = FlvTag(tag_type=8, data=prefix, raw=tag_hdr)
                    if not tag.is_sequence_header and ts_ms > max_ts_ms:
                        max_ts_ms = ts_ms

                fh.seek(tag_end)
                offset = tag_end
    except OSError as exc:
        log.warning("Failed scanning FLV %s during crash recovery: %s", path, exc)
    return max_ts_ms, file_size, keyframes_ms


async def recover_crashed_sessions(
    conn: aiosqlite.Connection,
    *,
    recordings_root: Path | None = None,
    clock: Clock | None = None,
) -> list[str]:
    """Mark leftover ``status='recording'`` sessions as ``crash_recovered`` on startup.

    Also resets interrupted clip exports (``queued``/``exporting``), master exports, and
    subtitle jobs to ``failed`` so users can retry them, and repairs zero-duration parts/sessions
    by scanning on-disk FLV tags. Returns the list of newly recovered session IDs.
    """
    now_iso = format_utc_iso((clock or get_clock()).now())

    async with conn.execute(
        """
        SELECT id, dir_rel_path, base_dir, status, duration_ms
        FROM record_sessions
        WHERE status = 'recording'
           OR (status = 'crash_recovered' AND raw_purged = 0 AND (
                duration_ms <= 0
                OR EXISTS (
                    SELECT 1 FROM raw_parts p
                    WHERE p.session_id = record_sessions.id AND p.duration_ms <= 0
                )
           ))
        """
    ) as cursor:
        candidate_sessions = await cursor.fetchall()

    recovered_ids: list[str] = []
    # Pre-scan FLV files off-thread before opening the SQLite write transaction.
    part_updates: list[tuple[int, int, int, str, str]] = []
    part_size_only_updates: list[tuple[int, str]] = []
    session_updates: list[tuple[str, bool, int]] = []

    for row in candidate_sessions:
        sid = str(row["id"])
        was_recording = str(row["status"]) == "recording"
        if was_recording:
            recovered_ids.append(sid)

        dir_rel = str(row["dir_rel_path"])
        row_base = str(row["base_dir"] or "").strip()
        effective_root = Path(row_base).expanduser() if row_base else recordings_root
        raw_dir = (
            effective_root / dir_rel / "raw"
            if effective_root is not None and dir_rel
            else None
        )

        async with conn.execute(
            """
            SELECT id, file_name, logical_start_ms, logical_end_ms, duration_ms, keyframes_json
            FROM raw_parts
            WHERE session_id = ?
            ORDER BY part_index ASC
            """,
            (sid,),
        ) as pcur:
            parts = await pcur.fetchall()

        session_max_end_ms = max(0, int(row["duration_ms"] or 0))
        for part in parts:
            pid = str(part["id"])
            p_start = max(0, int(part["logical_start_ms"] or 0))
            p_end = max(0, int(part["logical_end_ms"] or 0))
            p_dur = max(0, int(part["duration_ms"] or 0))
            try:
                existing_kfs = json.loads(str(part["keyframes_json"] or "[]"))
                if not isinstance(existing_kfs, list):
                    existing_kfs = []
            except json.JSONDecodeError:
                existing_kfs = []

            if raw_dir is not None and raw_dir.is_dir():
                fpath = raw_dir / str(part["file_name"])
                if fpath.is_file():
                    needs_scan = p_dur <= 0 or p_end <= p_start or not existing_kfs
                    if needs_scan:
                        scanned_dur_ms, scanned_size, scanned_kfs = await asyncio.to_thread(
                            _scan_flv_file, fpath
                        )
                        new_dur = max(p_dur, scanned_dur_ms)
                        new_end = max(p_end, p_start + new_dur)
                        final_kfs = scanned_kfs if scanned_kfs else [int(x) for x in existing_kfs]
                        part_updates.append(
                            (scanned_size, new_dur, new_end, json.dumps(final_kfs), pid)
                        )
                        session_max_end_ms = max(session_max_end_ms, new_end)
                    else:
                        size = fpath.stat().st_size
                        part_size_only_updates.append((size, pid))
                        session_max_end_ms = max(session_max_end_ms, p_end, p_start + p_dur)
                    continue

            session_max_end_ms = max(session_max_end_ms, p_end, p_start + p_dur)

        session_updates.append((sid, was_recording, session_max_end_ms))

    async with transaction(conn):
        await conn.execute(
            """
            UPDATE clips
            SET status = 'failed',
                error = 'LiveCut 上次意外退出，这项任务没有完成，请点击重试',
                updated_at = ?
            WHERE status IN ('queued', 'exporting')
            """,
            (now_iso,),
        )
        await conn.execute(
            """
            UPDATE record_sessions
            SET master_export_status = 'failed',
                master_export_error = 'LiveCut 上次意外退出，这项任务没有完成，请点击重试',
                updated_at = ?
            WHERE master_export_status = 'exporting'
            """,
            (now_iso,),
        )
        await conn.execute(
            """
            UPDATE record_sessions
            SET master_subtitle_status = 'failed',
                master_subtitle_error = 'LiveCut 上次意外退出，这项任务没有完成，请点击重试',
                updated_at = ?
            WHERE master_subtitle_status IN ('queued', 'running')
            """,
            (now_iso,),
        )
        await conn.execute(
            """
            UPDATE clips
            SET subtitle_status = 'failed',
                subtitle_error = 'LiveCut 上次意外退出，这项任务没有完成，请点击重试',
                updated_at = ?
            WHERE subtitle_status IN ('queued', 'running')
            """,
            (now_iso,),
        )

        for size_bytes, new_dur, new_end, kfs_json, pid in part_updates:
            await conn.execute(
                """
                UPDATE raw_parts
                SET size_bytes = ?, duration_ms = ?, logical_end_ms = ?, keyframes_json = ?
                WHERE id = ?
                """,
                (size_bytes, new_dur, new_end, kfs_json, pid),
            )

        for size_bytes, pid in part_size_only_updates:
            await conn.execute(
                "UPDATE raw_parts SET size_bytes = ? WHERE id = ?",
                (size_bytes, pid),
            )

        for sid, was_recording, max_end_ms in session_updates:
            if was_recording:
                await conn.execute(
                    """
                    UPDATE record_sessions
                    SET status = 'crash_recovered',
                        duration_ms = CASE
                            WHEN duration_ms <= 0 THEN ?
                            ELSE MAX(duration_ms, ?)
                        END,
                        ended_at = COALESCE(ended_at, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (max_end_ms, max_end_ms, now_iso, now_iso, sid),
                )
            elif max_end_ms > 0:
                await conn.execute(
                    """
                    UPDATE record_sessions
                    SET duration_ms = MAX(duration_ms, ?),
                        updated_at = ?
                    WHERE id = ? AND duration_ms < ?
                    """,
                    (max_end_ms, now_iso, sid, max_end_ms),
                )

    return recovered_ids
