"""Runtime settings & parameter persistence (PRD Appendix A)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aiosqlite

from app.core.clock import Clock, format_utc_iso, get_clock
from app.core.paths import data_dir
from app.core.paths import recordings_dir as default_recordings_dir
from app.db.database import transaction

DEFAULT_ASR_MODEL_NAME = "Qwen3-ASR-1.7B-6bit"
MAX_ASR_HOTWORDS = 150
DEFAULT_ASR_HOTWORDS: tuple[str, ...] = ()
VALID_ASR_PROVIDERS: tuple[str, ...] = ("local_qwen", "cloud_api")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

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
    "asr_models_dir": "",
    "asr_model_name": DEFAULT_ASR_MODEL_NAME,
    "asr_hotwords": [],
    "asr_auto_transcribe": False,
    "asr_provider": "local_qwen",
    "setup_completed": False,
    "update_repo": "",
}


def validate_github_repo(raw_repo: str) -> str:
    """Validate GitHub repository slug (``owner/repo``) or empty string."""
    cleaned = raw_repo.strip()
    if not cleaned:
        return ""
    if ".." in cleaned or not _GITHUB_REPO_RE.match(cleaned):
        raise ValueError("update_repo 格式无效，应为 owner/repo 或留空")
    return cleaned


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


def _is_valid_qwen_model_dir(model_dir: Path) -> bool:
    if not model_dir.is_dir():
        return False
    return (model_dir / "config.json").is_file() and any(model_dir.glob("*.safetensors"))


def _has_qwen_model(models_dir: Path, model_name: str | None = None) -> bool:
    if not models_dir.is_dir():
        return False
    if model_name is not None:
        return _is_valid_qwen_model_dir(models_dir / model_name)
    try:
        for child in models_dir.iterdir():
            if child.name.startswith("Qwen3-ASR-") and _is_valid_qwen_model_dir(child):
                return True
    except OSError:
        return False
    return False


def default_asr_models_dir(data_root: Path | None = None) -> Path:
    """Auto-detect default local ASR models directory without writing to external paths.

    Order:
    1. ``<data_root>/models`` if it already contains ``Qwen3-ASR-1.7B-6bit``;
    2. Existing local shared model cache (read-only reuse) if valid ``Qwen3-ASR-*`` weights exist;
    3. Fallback to ``<data_root>/models``.
    """
    local_models = (data_dir(data_root) / "models").resolve()
    if _has_qwen_model(local_models, DEFAULT_ASR_MODEL_NAME):
        return local_models
    shared_cache_models = (Path.home() / ".live-auto" / "models").resolve()
    if _has_qwen_model(shared_cache_models):
        return shared_cache_models
    return local_models


def resolve_asr_models_dir(params: Mapping[str, Any], data_root: Path | None = None) -> Path:
    """Resolve effective ASR models directory from stored params or auto-detected default."""
    raw = str(params.get("asr_models_dir") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return default_asr_models_dir(data_root)


def validate_directory_path(raw_path: str) -> str:
    """Validate a directory path without writing into it (safe for read-only model dirs)."""
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    try:
        target = Path(cleaned).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"模型目录路径无效：{exc}") from exc
    if target.exists() and not target.is_dir():
        raise ValueError(f"模型目录路径不是文件夹：{target}")
    return str(target)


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
    if key == "asr_models_dir":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("asr_models_dir must be a string path")
        return validate_directory_path(value)
    if key == "asr_model_name":
        # Qwen3-ASR-1.7B-6bit is the sole supported high-accuracy offline ASR model.
        return DEFAULT_ASR_MODEL_NAME
    if key == "asr_hotwords":
        if not isinstance(value, (list, tuple)):
            raise ValueError("asr_hotwords must be a list of strings")
        seen: set[str] = set()
        cleaned_words: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("asr_hotwords items must be strings")
            w = item.strip()
            if w and w not in seen:
                seen.add(w)
                cleaned_words.append(w)
        if len(cleaned_words) > MAX_ASR_HOTWORDS:
            raise ValueError(f"asr_hotwords 最多支持 {MAX_ASR_HOTWORDS} 条热词")
        return cleaned_words
    if key == "asr_auto_transcribe":
        if not isinstance(value, bool):
            raise ValueError("asr_auto_transcribe must be a boolean")
        return value
    if key == "asr_provider":
        if value not in VALID_ASR_PROVIDERS:
            raise ValueError("asr_provider must be 'local_qwen' or 'cloud_api'")
        return str(value)
    if key == "setup_completed":
        if not isinstance(value, bool):
            raise ValueError("setup_completed must be a boolean")
        return value
    if key == "update_repo":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("update_repo must be a string")
        return validate_github_repo(value)
    raise ValueError(f"Unknown parameter key: {key!r}")


async def get_all_params(
    conn: aiosqlite.Connection,
    *,
    data_root: Path | None = None,
) -> dict[str, Any]:
    """Return all settings merged with PRD Appendix A defaults."""
    result: dict[str, Any] = dict(DEFAULT_PARAMS)
    result["reconnect_backoff_sec"] = list(DEFAULT_PARAMS["reconnect_backoff_sec"])
    result["asr_hotwords"] = list(DEFAULT_PARAMS["asr_hotwords"])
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
    if not str(result.get("asr_models_dir") or "").strip():
        result["asr_models_dir"] = str(default_asr_models_dir(data_root))
    result["asr_model_name"] = DEFAULT_ASR_MODEL_NAME
    if not isinstance(result.get("asr_hotwords"), list):
        result["asr_hotwords"] = list(DEFAULT_ASR_HOTWORDS)
    if result.get("asr_provider") not in VALID_ASR_PROVIDERS:
        result["asr_provider"] = "local_qwen"
    result["setup_completed"] = bool(result.get("setup_completed", False))
    raw_repo = str(result.get("update_repo") or "").strip()
    if not raw_repo:
        env_repo = os.environ.get("LIVE_CUT_UPDATE_REPO", "").strip()
        if env_repo and ".." not in env_repo and _GITHUB_REPO_RE.match(env_repo):
            raw_repo = env_repo
    result["update_repo"] = raw_repo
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
