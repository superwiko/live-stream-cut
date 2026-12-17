"""Stdlib-only hot-patch overlay bootstrapper with boot canary rollback.

This module MUST only import Python standard library modules because it runs
inside ``desktop_entry.py`` before any ``app.*`` module is imported.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

log = logging.getLogger("overlay_bootstrap")

CURRENT_RUNTIME_ABI = "2"
_SEMVER_RE = re.compile(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")


def parse_semver_simple(tag: str) -> tuple[int, int, int]:
    """Parse ``v1.2.3`` or ``1.2.3`` into a comparable ``(major, minor, patch)`` tuple."""
    cleaned = tag.strip()
    match = _SEMVER_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid semver tag: {tag!r}")
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    patch = int(match.group(3)) if match.group(3) is not None else 0
    return (major, minor, patch)


def _overlay_root(data_root: Path) -> Path:
    return data_root.expanduser().resolve() / "overlay"


def _state_file(data_root: Path) -> Path:
    return _overlay_root(data_root) / "state.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".state.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _read_state(state_path: Path) -> dict[str, Any] | None:
    if not state_path.is_file():
        return None
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _is_valid_overlay_dir(overlay_root: Path, candidate: Path) -> bool:
    try:
        resolved_root = overlay_root.resolve()
        resolved_candidate = candidate.expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    if resolved_candidate == resolved_root:
        return False
    if not resolved_candidate.is_relative_to(resolved_root):
        return False
    if not resolved_candidate.is_dir():
        return False
    if not (resolved_candidate / "backend" / "app" / "__init__.py").is_file():
        return False
    return (resolved_candidate / "frontend_dist" / "index.html").is_file()


def _cleanup_stale_overlay(overlay_root: Path, *, remove_dirs: bool = False) -> None:
    state_path = overlay_root / "state.json"
    with contextlib.suppress(OSError):
        if state_path.exists():
            state_path.unlink()
    if remove_dirs and overlay_root.is_dir():
        for entry in list(overlay_root.iterdir()):
            if entry.is_dir() and (
                entry.name.startswith("v")
                or entry.name.endswith(".staging")
                or ".old." in entry.name
            ):
                with contextlib.suppress(OSError):
                    shutil.rmtree(entry)


def _prune_overlay_dirs(overlay_root: Path, *, keep_paths: set[Path]) -> None:
    """Remove obsolete intermediate overlay directories, keeping only ``keep_paths``."""
    if not overlay_root.is_dir():
        return
    resolved_keeps = {p.expanduser().resolve() for p in keep_paths}
    for entry in list(overlay_root.iterdir()):
        if not entry.is_dir():
            continue
        if not (
            entry.name.startswith("v")
            or entry.name.endswith(".staging")
            or ".old." in entry.name
        ):
            continue
        with contextlib.suppress(OSError):
            if entry.resolve() not in resolved_keeps:
                shutil.rmtree(entry)


def _activate_overlay_env(active_path: Path, active_version: str) -> Path:
    resolved = active_path.resolve()
    backend_dir = str((resolved / "backend").resolve())
    if not sys.path or sys.path[0] != backend_dir:
        while backend_dir in sys.path:
            sys.path.remove(backend_dir)
        sys.path.insert(0, backend_dir)

    os.environ["LIVE_CUT_FRONTEND_DIST"] = str((resolved / "frontend_dist").resolve())
    os.environ["LIVE_CUT_OVERLAY_DIR"] = str(resolved)
    os.environ["LIVE_CUT_OVERLAY_VERSION"] = active_version
    return resolved


def _clear_inherited_overlay_env(overlay_root: Path) -> None:
    """Scrub stale overlay env vars inherited across macOS ``open`` relaunches."""
    had_overlay_dir = bool(os.environ.pop("LIVE_CUT_OVERLAY_DIR", "").strip())
    os.environ.pop("LIVE_CUT_OVERLAY_VERSION", None)

    frontend_raw = os.environ.get("LIVE_CUT_FRONTEND_DIST", "").strip()
    if not frontend_raw:
        return
    if had_overlay_dir:
        os.environ.pop("LIVE_CUT_FRONTEND_DIST", None)
        return
    try:
        resolved_root = overlay_root.resolve()
        resolved_frontend = Path(frontend_raw).expanduser().resolve()
        if resolved_frontend.is_relative_to(resolved_root) or not (
            resolved_frontend / "index.html"
        ).is_file():
            os.environ.pop("LIVE_CUT_FRONTEND_DIST", None)
    except (OSError, RuntimeError):
        os.environ.pop("LIVE_CUT_FRONTEND_DIST", None)


def bootstrap_overlay(
    data_root: Path,
    *,
    bundled_version: str,
    runtime_abi: str = CURRENT_RUNTIME_ABI,
) -> Path | None:
    """Activate a validated hot-patch overlay before any ``app.*`` import.

    Implements boot canary rollback:
    - When ``status == "pending"`` and ``boot_attempts == 0``, increments
      ``boot_attempts`` to ``1`` before loading the overlay.
    - When ``status == "pending"`` and ``boot_attempts >= 1``, assumes the
      previous launch crashed before becoming healthy and rolls back to
      ``previous_version`` (if still newer than ``bundled_version``) or clears
      state to fall back to the bundled ``.app``.
    """
    overlay_root = _overlay_root(data_root)
    # Always scrub stale overlay env vars first (e.g. inherited via macOS `open`
    # after an in-app DMG upgrade or ABI bump) so bundled launches never report
    # the previous overlay version.
    _clear_inherited_overlay_env(overlay_root)
    state_path = overlay_root / "state.json"
    if not state_path.is_file():
        return None

    state = _read_state(state_path)
    if state is None:
        log.warning("Corrupt overlay state.json at %s; ignoring overlay", state_path)
        _cleanup_stale_overlay(overlay_root, remove_dirs=False)
        return None

    state_abi = str(state.get("runtime_abi") or "").strip()
    if state_abi != runtime_abi:
        log.info(
            "Overlay runtime ABI mismatch (state=%r, runtime=%r); cleaning stale overlay",
            state_abi,
            runtime_abi,
        )
        _cleanup_stale_overlay(overlay_root, remove_dirs=True)
        return None

    active_version = str(state.get("active_version") or "").strip().lstrip("vV")
    active_path_raw = str(state.get("active_path") or "").strip()
    if not active_version or not active_path_raw:
        _cleanup_stale_overlay(overlay_root, remove_dirs=False)
        return None

    try:
        bundled_ver = parse_semver_simple(bundled_version)
        active_ver = parse_semver_simple(active_version)
    except ValueError:
        log.warning(
            "Invalid semver in overlay bootstrap (bundled=%r, active=%r); clearing overlay",
            bundled_version,
            active_version,
        )
        _cleanup_stale_overlay(overlay_root, remove_dirs=False)
        return None

    if bundled_ver >= active_ver:
        log.info(
            "Bundled version %s >= overlay version %s; cleaning up obsolete overlay",
            bundled_version,
            active_version,
        )
        _cleanup_stale_overlay(overlay_root, remove_dirs=True)
        return None

    status = str(state.get("status") or "").strip()
    raw_attempts = state.get("boot_attempts", 0)
    try:
        boot_attempts = int(raw_attempts)
    except (TypeError, ValueError):
        boot_attempts = 0

    if status == "pending" and boot_attempts >= 1:
        log.warning(
            "Overlay %s crashed on previous pending boot (attempts=%d); rolling back",
            active_version,
            boot_attempts,
        )
        prev_version = str(state.get("previous_version") or "").strip().lstrip("vV")
        prev_path_raw = str(state.get("previous_path") or "").strip()
        if prev_version and prev_path_raw:
            try:
                prev_ver = parse_semver_simple(prev_version)
            except ValueError:
                prev_ver = (0, 0, 0)
            prev_path = Path(prev_path_raw).expanduser().resolve()
            if prev_ver > bundled_ver and _is_valid_overlay_dir(overlay_root, prev_path):
                rolled_state: dict[str, Any] = {
                    "active_version": prev_version,
                    "active_path": str(prev_path),
                    "previous_version": None,
                    "previous_path": None,
                    "runtime_abi": runtime_abi,
                    "status": "healthy",
                    "boot_attempts": 0,
                }
                with contextlib.suppress(OSError):
                    _atomic_write_json(state_path, rolled_state)
                log.info("Rolled back overlay to previous healthy version %s", prev_version)
                return _activate_overlay_env(prev_path, prev_version)

        _cleanup_stale_overlay(overlay_root, remove_dirs=False)
        log.info("Rolled back to bundled app version %s", bundled_version)
        return None

    if status not in ("pending", "healthy"):
        _cleanup_stale_overlay(overlay_root, remove_dirs=False)
        return None

    active_path = Path(active_path_raw).expanduser().resolve()
    if not _is_valid_overlay_dir(overlay_root, active_path):
        log.warning("Overlay directory invalid or missing required files: %s", active_path)
        _cleanup_stale_overlay(overlay_root, remove_dirs=False)
        return None

    if status == "pending":
        updated_state = dict(state)
        updated_state["boot_attempts"] = max(1, boot_attempts + 1)
        try:
            _atomic_write_json(state_path, updated_state)
        except OSError as exc:
            log.warning("Failed to persist pending boot_attempts for overlay: %s", exc)
            return None

    return _activate_overlay_env(active_path, active_version)


def mark_overlay_healthy(data_root: Path) -> None:
    """Promote a ``pending`` overlay to ``healthy`` once backend health checks pass."""
    state_path = _state_file(data_root)
    state = _read_state(state_path)
    if state is None:
        return
    if str(state.get("status") or "").strip() != "pending":
        return

    updated_state = dict(state)
    updated_state["status"] = "healthy"
    updated_state["boot_attempts"] = 0
    updated_state["previous_version"] = None
    updated_state["previous_path"] = None
    try:
        _atomic_write_json(state_path, updated_state)
    except OSError as exc:
        log.warning("Failed to mark overlay healthy: %s", exc)
        return

    active_path_raw = str(updated_state.get("active_path") or "").strip()
    if active_path_raw:
        _prune_overlay_dirs(
            _overlay_root(data_root),
            keep_paths={Path(active_path_raw).expanduser().resolve()},
        )


def stage_overlay_activation(
    data_root: Path,
    *,
    version: str,
    overlay_dir: Path,
    runtime_abi: str = CURRENT_RUNTIME_ABI,
) -> Path:
    """Atomically write ``state.json`` to activate ``overlay_dir`` on next restart."""
    clean_version = version.strip().lstrip("vV")
    parse_semver_simple(clean_version)

    overlay_root = _overlay_root(data_root)
    overlay_root.mkdir(parents=True, exist_ok=True)
    resolved_dir = overlay_dir.expanduser().resolve()
    if not _is_valid_overlay_dir(overlay_root, resolved_dir):
        raise ValueError(f"Invalid overlay directory: {resolved_dir}")

    state_path = overlay_root / "state.json"
    existing = _read_state(state_path)

    previous_version: str | None = None
    previous_path: str | None = None
    if existing is not None and str(existing.get("runtime_abi") or "").strip() == runtime_abi:
        existing_status = str(existing.get("status") or "").strip()
        existing_ver = str(existing.get("active_version") or "").strip().lstrip("vV")
        existing_path = str(existing.get("active_path") or "").strip()
        if existing_status == "healthy" and existing_ver and existing_path:
            if existing_ver != clean_version and _is_valid_overlay_dir(
                overlay_root, Path(existing_path)
            ):
                previous_version = existing_ver
                previous_path = str(Path(existing_path).expanduser().resolve())
        else:
            prev_ver = str(existing.get("previous_version") or "").strip().lstrip("vV")
            prev_p = str(existing.get("previous_path") or "").strip()
            if (
                prev_ver
                and prev_p
                and prev_ver != clean_version
                and _is_valid_overlay_dir(overlay_root, Path(prev_p))
            ):
                previous_version = prev_ver
                previous_path = str(Path(prev_p).expanduser().resolve())

    new_state: dict[str, Any] = {
        "active_version": clean_version,
        "active_path": str(resolved_dir),
        "previous_version": previous_version,
        "previous_path": previous_path,
        "runtime_abi": runtime_abi,
        "status": "pending",
        "boot_attempts": 0,
    }
    _atomic_write_json(state_path, new_state)
    keep: set[Path] = {resolved_dir}
    if previous_path:
        keep.add(Path(previous_path).expanduser().resolve())
    _prune_overlay_dirs(overlay_root, keep_paths=keep)
    return state_path
