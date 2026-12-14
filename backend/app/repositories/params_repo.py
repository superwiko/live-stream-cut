"""Runtime settings & parameter persistence (PRD Appendix A)."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aiosqlite

from app.core.clock import Clock, format_utc_iso, get_clock
from app.core.paths import recordings_dir as default_recordings_dir
from app.db.database import transaction

DEFAULT_PARAMS: dict[str, Any] = {
    "recordings_dir": "",
    "slice_mode": "copy",
    "min_clip_sec": 1.0,
    "auto_export_tail": True,
    "prebuffer_gop_sec": 3.0,
    "disk_warn_gb": 5.0,
    "disk_stop_gb": 1.0,
    "reconnect_backoff_sec": [1, 30],
    "raw_retention_days": 0,
}


def validate_writable_directory(raw_path: str) -> str:
    """Ensure ``raw_path`` can be created as a directory and is writable; return resolved path."""
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    try:
        target = Path(cleaned).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"录像目录路径无效：{exc}") from exc

    if target.exists() and not target.is_dir():
        raise ValueError(f"录像目录路径不是文件夹：{target}")

    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"无法创建录像目录 {target}：{exc}") from exc

    # Verify actual write permission by creating and removing a tiny probe file.
    probe_path: Path | None = None
    try:
        fd, probe_name = tempfile.mkstemp(prefix=".lsc_write_check_", dir=str(target))
        probe_path = Path(probe_name)
        os.close(fd)
    except OSError as exc:
        raise ValueError(f"录像目录无写入权限 {target}：{exc}") from exc
    finally:
        if probe_path is not None:
            with contextlib.suppress(OSError):
                probe_path.unlink()

    return str(target)


def resolve_recordings_dir(params: Mapping[str, Any], data_root: Path | None = None) -> Path:
    """Resolve effective recordings root directory from stored params or default data_root."""
    raw = str(params.get("recordings_dir") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return default_recordings_dir(data_root)


def _validate_param(key: str, value: Any) -> Any:
    if key == "recordings_dir":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("recordings_dir must be a string path")
        return validate_writable_directory(value)
    if key == "slice_mode":
        if value not in ("copy", "smart_cut"):
            raise ValueError("slice_mode must be 'copy' or 'smart_cut'")
        return str(value)
    if key == "min_clip_sec":
        val = float(value)
        if not (0.5 <= val <= 10.0):
            raise ValueError("min_clip_sec must be between 0.5 and 10.0")
        return round(val, 2)
    if key == "auto_export_tail":
        if not isinstance(value, bool):
            raise ValueError("auto_export_tail must be a boolean")
        return value
    if key == "prebuffer_gop_sec":
        val = float(value)
        if not (1.0 <= val <= 10.0):
            raise ValueError("prebuffer_gop_sec must be between 1.0 and 10.0")
        return round(val, 2)
    if key == "disk_warn_gb":
        val = float(value)
        if val < 0.5:
            raise ValueError("disk_warn_gb must be >= 0.5")
        return round(val, 2)
    if key == "disk_stop_gb":
        val = float(value)
        if val < 0.2:
            raise ValueError("disk_stop_gb must be >= 0.2")
        return round(val, 2)
    if key == "reconnect_backoff_sec":
        if (
            not isinstance(value, (list, tuple))
            or len(value) != 2
            or not isinstance(value[0], (int, float))
            or not isinstance(value[1], (int, float))
        ):
            raise ValueError("reconnect_backoff_sec must be a 2-element [min_sec, max_sec] list")
        lo, hi = float(value[0]), float(value[1])
        if lo <= 0 or hi < lo:
            raise ValueError("reconnect_backoff_sec requires 0 < min <= max")
        return [int(lo) if lo.is_integer() else lo, int(hi) if hi.is_integer() else hi]
    if key == "raw_retention_days":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("raw_retention_days must be an integer")
        if not (0 <= value <= 3650):
            raise ValueError("raw_retention_days must be between 0 and 3650")
        return int(value)
    raise ValueError(f"Unknown parameter key: {key!r}")


async def get_all_params(
    conn: aiosqlite.Connection,
    *,
    data_root: Path | None = None,
) -> dict[str, Any]:
    """Return all settings merged with PRD Appendix A defaults."""
    result: dict[str, Any] = dict(DEFAULT_PARAMS)
    result["reconnect_backoff_sec"] = list(DEFAULT_PARAMS["reconnect_backoff_sec"])
    async with conn.execute("SELECT key, value_json FROM params") as cursor:
        rows = await cursor.fetchall()
    for row in rows:
        key = str(row["key"])
        if key not in DEFAULT_PARAMS:
            continue
        try:
            result[key] = json.loads(str(row["value_json"]))
        except json.JSONDecodeError:
            continue
    if not str(result.get("recordings_dir") or "").strip():
        result["recordings_dir"] = str(default_recordings_dir(data_root))
    return result


async def get_param(
    conn: aiosqlite.Connection,
    key: str,
    *,
    data_root: Path | None = None,
) -> Any:
    """Return a single parameter value with default fallback."""
    if key not in DEFAULT_PARAMS:
        raise KeyError(f"Unknown parameter key: {key!r}")
    params = await get_all_params(conn, data_root=data_root)
    return params[key]


async def set_params(
    conn: aiosqlite.Connection,
    updates: Mapping[str, Any],
    *,
    data_root: Path | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Validate and upsert one or more settings parameters."""
    validated: dict[str, Any] = {}
    for key, raw_value in updates.items():
        validated[key] = _validate_param(key, raw_value)

    current = await get_all_params(conn, data_root=data_root)
    merged_warn = float(validated.get("disk_warn_gb", current["disk_warn_gb"]))
    merged_stop = float(validated.get("disk_stop_gb", current["disk_stop_gb"]))
    if merged_stop > merged_warn:
        raise ValueError("disk_stop_gb must not exceed disk_warn_gb")

    if validated:
        now_iso = format_utc_iso((clock or get_clock()).now())
        async with transaction(conn):
            for key, value in validated.items():
                await conn.execute(
                    """
                    INSERT INTO params (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                      value_json = excluded.value_json,
                      updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(value, ensure_ascii=False), now_iso),
                )

    return await get_all_params(conn, data_root=data_root)
