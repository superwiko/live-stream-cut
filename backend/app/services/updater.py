"""GitHub Releases update checker, delta hot-patcher, and two-phase macOS self-updater."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from app.core.events import EventBus
from app.core.paths import logs_dir
from app.schemas import ws_console
from app.schemas.models import (
    UpdateCheckResponse,
    UpdateInstallState,
    UpdateInstallStatusModel,
    UpdateKind,
)
from overlay_bootstrap import CURRENT_RUNTIME_ABI, stage_overlay_activation

log = logging.getLogger("updater")

_SEMVER_RE = re.compile(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_ASSET_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ALLOWED_EXACT_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_DOWNLOAD_CHUNK_SIZE = 131_072
_SELF_UPDATE_TARGET_ENV = "LIVE_CUT_SELF_UPDATE_TARGET_APP"
_HOST_PID_ENV = "LIVE_CUT_HOST_PID"
_STALE_RELAUNCH_ENV_KEYS: tuple[str, ...] = (
    "LIVE_CUT_OVERLAY_VERSION",
    "LIVE_CUT_OVERLAY_DIR",
    "LIVE_CUT_FRONTEND_DIST",
    "LIVE_CUT_BUNDLED_BIN_DIR",
    "LIVE_CUT_HOST_PID",
    "LIVE_CUT_NO_GUI",
    "LIVE_CUT_SELF_UPDATE_TARGET_APP",
)
_REQUIRED_PATCH_FILES: frozenset[str] = frozenset(
    {
        "backend/app/__init__.py",
        "frontend_dist/index.html",
    }
)


@dataclass(frozen=True)
class HttpJsonResult:
    """Lightweight HTTP response container for injectable update checks."""

    status_code: int
    payload: Any = None
    text: str = ""


HttpGetFn = Callable[[str, Mapping[str, str], float], Awaitable[HttpJsonResult]]
DetectBundleFn = Callable[[], tuple[Path | None, bool, str | None]]
DownloadProgressFn = Callable[[int, int, float], None]
DownloadDmgFn = Callable[[str, Path, DownloadProgressFn, asyncio.Event], Awaitable[None]]
VerifyDmgFn = Callable[[Path, asyncio.Event], Awaitable[None]]
SpawnHelperFn = Callable[[Path], None]
ProbeCandidatesFn = Callable[[Sequence[tuple[str, str]]], Awaitable[list[tuple[str, str]]]]


class UpdateCancelledError(RuntimeError):
    """Raised internally when an in-flight update download/verification is cancelled."""


def parse_semver(tag: str) -> tuple[int, int, int]:
    """Parse ``v1.2.3`` or ``1.2.3`` into a comparable ``(major, minor, patch)`` tuple."""
    cleaned = tag.strip()
    match = _SEMVER_RE.match(cleaned)
    if not match:
        raise ValueError(f"无法解析语义化版本号：{tag!r}")
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    patch = int(match.group(3)) if match.group(3) is not None else 0
    return (major, minor, patch)


def normalize_sha256(raw: str | None) -> str | None:
    """Return lowercase 64-char hex SHA-256 string if valid, else ``None``."""
    if not raw:
        return None
    cleaned = raw.strip()
    if _SHA256_RE.match(cleaned):
        return cleaned.lower()
    return None


def compute_file_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a local file in streaming chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_DOWNLOAD_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def select_macos_dmg_asset(assets: Sequence[Any]) -> Mapping[str, Any] | None:
    """Pick the best macOS ``.dmg`` asset (preferring ``arm64``, falling back to any ``.dmg``)."""
    dmg_assets: list[Mapping[str, Any]] = []
    for item in assets:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        download_url = str(item.get("browser_download_url") or "").strip()
        if name.lower().endswith(".dmg") and download_url:
            dmg_assets.append(item)

    if not dmg_assets:
        return None

    for asset in dmg_assets:
        lower_name = str(asset.get("name") or "").lower()
        if "arm64" in lower_name or "aarch64" in lower_name:
            return asset

    return dmg_assets[0]


def select_manifest_asset(assets: Sequence[Any]) -> Mapping[str, Any] | None:
    """Pick the release ``*-manifest.json`` asset if present."""
    for item in assets:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        download_url = str(item.get("browser_download_url") or "").strip()
        lower = name.lower()
        if (lower.endswith("-manifest.json") or lower == "manifest.json") and download_url:
            return item
    return None


def select_patch_asset(assets: Sequence[Any]) -> Mapping[str, Any] | None:
    """Pick the release ``*-patch.tar.gz`` delta patch asset if present."""
    for item in assets:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        download_url = str(item.get("browser_download_url") or "").strip()
        lower = name.lower()
        if lower.endswith("-patch.tar.gz") and download_url:
            return item
    return None


def _find_enclosing_app_bundle(path: Path) -> Path | None:
    for candidate in (path, *path.parents):
        if candidate.name.lower().endswith(".app") and len(candidate.name) > 4:
            return candidate
    return None


def _is_inside_volumes(path: Path) -> bool:
    parts = path.parts
    return len(parts) >= 2 and parts[0] == "/" and parts[1] == "Volumes"


def detect_updatable_app_bundle(
    *,
    system_name: str | None = None,
    executable: str | Path | None = None,
    frozen: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path | None, bool, str | None]:
    """Detect whether the running process is a writable macOS ``.app`` bundle for self-update."""
    sys_name = system_name or platform.system()
    if sys_name != "Darwin":
        return (None, False, "在线自动升级仅支持 macOS 应用包")

    source_env = env if env is not None else os.environ
    env_override = source_env.get(_SELF_UPDATE_TARGET_ENV, "").strip()
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)

    if not is_frozen and not env_override:
        return (
            None,
            False,
            "当前为源码开发模式，请使用正式安装的 LiveCut.app 进行在线升级",
        )

    raw_target = Path(env_override) if env_override else Path(executable or sys.executable)
    expanded_target = raw_target.expanduser()
    resolved_target = expanded_target.resolve(strict=False)

    raw_bundle = _find_enclosing_app_bundle(expanded_target)
    resolved_bundle = _find_enclosing_app_bundle(resolved_target)
    bundle = resolved_bundle or raw_bundle
    if bundle is None:
        return (None, False, "未定位到有效的 .app 应用包，请手动下载新版 .dmg 安装")

    if (raw_bundle is not None and _is_inside_volumes(raw_bundle)) or _is_inside_volumes(bundle):
        return (bundle, False, "请先将 LiveCut.app 拖入「应用程序」目录后再在线升级")

    if not os.access(bundle.parent, os.W_OK):
        return (
            bundle,
            False,
            f"当前安装目录不可写（{bundle.parent}），请手动下载新版 .dmg 覆盖安装",
        )

    return (bundle, True, None)


def resolve_host_app_pid(env: Mapping[str, str] | None = None) -> int:
    """Return the outer host app PID from ``LIVE_CUT_HOST_PID`` (> 1), else ``os.getpid()``."""
    source_env = env if env is not None else os.environ
    raw = source_env.get(_HOST_PID_ENV, "").strip()
    if raw and raw.isascii() and raw.isdigit():
        pid = int(raw)
        if pid > 1:
            return pid
    return os.getpid()


def validate_update_download_url(raw_url: str) -> str:
    """Strictly allow only trusted GitHub Releases ``https://`` ``.dmg`` or ``.tar.gz`` URLs."""
    if not raw_url or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        raise ValueError("升级包下载地址无效（不允许控制字符）")
    if any(ch.isspace() for ch in raw_url):
        raise ValueError("升级包下载地址无效（不允许空白字符）")

    parsed = urlsplit(raw_url)
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise ValueError("仅允许 https:// 协议的升级包下载地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("升级包下载地址不允许包含凭据信息")

    host = parsed.hostname.lower().rstrip(".")
    if not host or host.startswith(".") or ".." in host:
        raise ValueError("升级包下载域名格式无效")

    trusted_host = (
        host in _ALLOWED_EXACT_DOWNLOAD_HOSTS
        or host.endswith(".githubusercontent.com")
        or host.endswith(".github.com")
    )
    if not trusted_host:
        raise ValueError(f"不受信任的升级包下载域名：{host}")

    lower_path = parsed.path.lower()
    if not (lower_path.endswith(".dmg") or lower_path.endswith(".tar.gz")):
        raise ValueError("升级包下载地址必须指向 .dmg 镜像或 .tar.gz 热更新包")

    return raw_url


def build_release_download_candidates(
    official_url: str,
    *,
    expected_sha256: str | None = None,
) -> list[tuple[str, str]]:
    """Build ordered ``(source_label, url)`` download candidates.

    Third-party domestic mirrors are ONLY enabled when a valid 64-char SHA-256
    digest is provided so tampered mirrors are always rejected.
    """
    if normalize_sha256(expected_sha256) is not None:
        return [
            ("国内加速线路 1", f"https://ghfast.top/{official_url}"),
            ("国内加速线路 2", f"https://gh-proxy.com/{official_url}"),
            ("GitHub 官方", official_url),
        ]
    return [("GitHub 官方", official_url)]


async def _default_probe_download_candidates(
    candidates: Sequence[tuple[str, str]],
    *,
    timeout_sec: float = 2.5,
) -> list[tuple[str, str]]:
    """Probe download candidates in parallel (HEAD) and put fastest responders first."""
    items = list(candidates)
    if len(items) <= 1:
        return items

    timeout = httpx.Timeout(timeout_sec)

    async def _probe_one(
        client: httpx.AsyncClient,
        idx: int,
        label: str,
        url: str,
    ) -> tuple[bool, float, int, tuple[str, str]]:
        started = time.monotonic()
        try:
            resp = await client.head(url, headers={"User-Agent": "live-stream-cut-updater"})
            ctype = (resp.headers.get("Content-Type") or "").lower()
            ok = resp.status_code in (200, 206) and not ctype.startswith("text/html")
            return (ok, time.monotonic() - started, idx, (label, url))
        except Exception:  # noqa: BLE001
            return (False, float("inf"), idx, (label, url))

    async with httpx.AsyncClient(follow_redirects=True, trust_env=True, timeout=timeout) as client:
        results = await asyncio.gather(
            *(_probe_one(client, idx, label, url) for idx, (label, url) in enumerate(items))
        )

    responsive = sorted(
        (r for r in results if r[0]),
        key=lambda item: (item[1], item[2]),
    )
    unresponsive = sorted(
        (r for r in results if not r[0]),
        key=lambda item: item[2],
    )

    ordered: list[tuple[str, str]] = [r[3] for r in responsive] + [r[3] for r in unresponsive]
    # Guarantee the official GitHub URL is always present as fallback.
    official = items[-1]
    if official not in ordered:
        ordered.append(official)
    return ordered


def _sanitize_asset_name(
    asset_name: str | None,
    download_url: str,
    target_version: str | None = None,
    *,
    update_kind: UpdateKind = "dmg",
) -> str:
    ext = ".tar.gz" if update_kind == "patch" else ".dmg"
    candidate = ""
    if asset_name and asset_name.strip():
        candidate = Path(asset_name.strip()).name
    else:
        url_path = unquote(urlsplit(download_url).path)
        candidate = Path(url_path).name

    cleaned = _SAFE_ASSET_CHARS_RE.sub("_", candidate).strip("._-")
    if not cleaned:
        ver_slug = _SAFE_ASSET_CHARS_RE.sub("_", (target_version or "").strip()).strip("._-")
        suffix = f"patch{ext}" if update_kind == "patch" else f"update{ext}"
        cleaned = f"LiveCut-{ver_slug}-{suffix}" if ver_slug else f"LiveCut-{suffix}"
    if not cleaned.lower().endswith(ext):
        cleaned = f"{cleaned}{ext}"
    return cleaned[:200]


def _normalize_tar_member_path(raw_name: str) -> PurePosixPath:
    if not raw_name or "\x00" in raw_name or "\\" in raw_name:
        raise RuntimeError(f"热更新包包含非法路径：{raw_name!r}")
    if raw_name.startswith("/"):
        raise RuntimeError(f"热更新包禁止绝对路径：{raw_name!r}")
    cleaned = raw_name
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned in ("", "."):
        return PurePosixPath(".")
    posix_path = PurePosixPath(cleaned)
    if posix_path.is_absolute():
        raise RuntimeError(f"热更新包禁止绝对路径：{raw_name!r}")
    for part in posix_path.parts:
        if part == ".." or ":" in part:
            raise RuntimeError(f"热更新包包含越界路径：{raw_name!r}")
    return posix_path


def _validate_tar_members(tf: tarfile.TarFile) -> list[tuple[tarfile.TarInfo, PurePosixPath]]:
    validated: list[tuple[tarfile.TarInfo, PurePosixPath]] = []
    seen_files: set[str] = set()
    for member in tf.getmembers():
        if member.issym() or member.islnk() or member.isdev() or member.isfifo():
            raise RuntimeError(
                f"热更新包包含不安全的文件类型（禁止符号链接或特殊设备文件）：{member.name!r}"
            )
        if not (member.isfile() or member.isdir()):
            raise RuntimeError(f"热更新包包含不支持的文件类型：{member.name!r}")

        rel_path = _normalize_tar_member_path(member.name)
        if rel_path == PurePosixPath("."):
            continue
        validated.append((member, rel_path))
        if member.isfile():
            seen_files.add(rel_path.as_posix())

    missing = [req for req in sorted(_REQUIRED_PATCH_FILES) if req not in seen_files]
    if missing:
        raise RuntimeError(f"热更新包结构不完整，缺少必要文件：{', '.join(missing)}")
    return validated


def verify_patch_archive(archive_path: Path) -> None:
    """Verify a ``.tar.gz`` hot-patch archive is safe and contains required overlay entries."""
    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            _validate_tar_members(tf)
    except tarfile.TarError as exc:
        raise RuntimeError(f"热更新包损坏或无法解压：{exc}") from exc


def safe_extract_patch_archive(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract a validated ``.tar.gz`` hot-patch archive into ``dest_dir``."""
    resolved_dest = dest_dir.expanduser().resolve()
    if resolved_dest.exists():
        shutil.rmtree(resolved_dest)
    resolved_dest.mkdir(parents=True, exist_ok=True)

    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            validated = _validate_tar_members(tf)
            for member, rel_path in validated:
                target = (resolved_dest / Path(*rel_path.parts)).resolve()
                if not target.is_relative_to(resolved_dest):
                    raise RuntimeError(f"热更新包路径越界：{member.name!r}")
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src_fh = tf.extractfile(member)
                    if src_fh is None:
                        raise RuntimeError(f"无法读取热更新包内文件：{member.name!r}")
                    with src_fh, target.open("wb") as out_fh:
                        shutil.copyfileobj(src_fh, out_fh, length=_DOWNLOAD_CHUNK_SIZE)
                    mode = 0o755 if (member.mode & 0o111) else 0o644
                    with contextlib.suppress(OSError):
                        os.chmod(target, mode)
    except tarfile.TarError as exc:
        shutil.rmtree(resolved_dest, ignore_errors=True)
        raise RuntimeError(f"解压热更新包失败：{exc}") from exc
    except Exception:
        shutil.rmtree(resolved_dest, ignore_errors=True)
        raise

    if not (resolved_dest / "backend" / "app" / "__init__.py").is_file() or not (
        resolved_dest / "frontend_dist" / "index.html"
    ).is_file():
        shutil.rmtree(resolved_dest, ignore_errors=True)
        raise RuntimeError("解压后的热更新目录缺少必要文件")


def render_relaunch_script(
    pid: int,
    target_app: Path,
    log_file: Path,
    *,
    script_path: Path | None = None,
) -> str:
    """Render a minimal detached ``/bin/sh`` script that waits for PID exit and reopens app."""
    if pid <= 0:
        raise ValueError(f"无效的进程 PID：{pid}")

    q_target = shlex.quote(str(target_app))
    q_log = shlex.quote(str(log_file))
    q_log_dir = shlex.quote(str(log_file.parent))
    q_script = shlex.quote(str(script_path)) if script_path is not None else "''"

    return (
        "#!/bin/sh\n"
        "set -u\n\n"
        f"APP_PID={int(pid)}\n"
        f"TARGET_APP={q_target}\n"
        f"LOG_FILE={q_log}\n"
        f"LOG_DIR={q_log_dir}\n"
        f"SCRIPT_PATH={q_script}\n\n"
        'mkdir -p "$LOG_DIR"\n'
        'exec >>"$LOG_FILE" 2>&1\n\n'
        "log_msg() {\n"
        '  printf "[%s] %s\\n" "$(date \'+%Y-%m-%d %H:%M:%S\')" "$1"\n'
        "}\n\n"
        'log_msg "Starting LiveCut relaunch helper (pid=$APP_PID, target=$TARGET_APP)"\n\n'
        "i=0\n"
        'while [ "$i" -lt 100 ]; do\n'
        '  if ! kill -0 "$APP_PID" 2>/dev/null; then\n'
        "    break\n"
        "  fi\n"
        "  sleep 0.2\n"
        "  i=$((i + 1))\n"
        "done\n\n"
        'if kill -0 "$APP_PID" 2>/dev/null; then\n'
        '  log_msg "Process $APP_PID still running after 20s; sending SIGTERM"\n'
        '  kill -TERM "$APP_PID" 2>/dev/null || true\n'
        "  sleep 1\n"
        "fi\n\n"
        'if [ -n "$SCRIPT_PATH" ] && [ -f "$SCRIPT_PATH" ]; then\n'
        '  rm -f "$SCRIPT_PATH" >/dev/null 2>&1 || true\n'
        "fi\n\n"
        f"unset {' '.join(_STALE_RELAUNCH_ENV_KEYS)}\n\n"
        'log_msg "Hot-patch overlay staged; relaunching $TARGET_APP"\n'
        'open "$TARGET_APP"\n'
        "exit 0\n"
    )


def render_apply_update_script(
    *,
    pid: int,
    dmg_path: Path,
    target_app: Path,
    log_file: Path,
    mount_dir: Path | None = None,
    backup_app: Path | None = None,
    script_path: Path | None = None,
) -> str:
    """Render an atomic POSIX ``/bin/sh`` helper script for macOS ``.app`` swap + relaunch."""
    if pid <= 0:
        raise ValueError(f"无效的进程 PID：{pid}")

    resolved_backup = backup_app or Path(f"{target_app}.bak.{pid}")
    resolved_mount = mount_dir or (dmg_path.parent / f".apply-mount-{pid}-{uuid.uuid4().hex[:8]}")

    q_dmg = shlex.quote(str(dmg_path))
    q_target = shlex.quote(str(target_app))
    q_backup = shlex.quote(str(resolved_backup))
    q_mount = shlex.quote(str(resolved_mount))
    q_log = shlex.quote(str(log_file))
    q_log_dir = shlex.quote(str(log_file.parent))
    q_script = shlex.quote(str(script_path)) if script_path is not None else "''"

    return (
        "#!/bin/sh\n"
        "set -u\n\n"
        f"APP_PID={int(pid)}\n"
        f"DMG_PATH={q_dmg}\n"
        f"TARGET_APP={q_target}\n"
        f"BACKUP_APP={q_backup}\n"
        f"MOUNT_DIR={q_mount}\n"
        f"LOG_FILE={q_log}\n"
        f"LOG_DIR={q_log_dir}\n"
        f"SCRIPT_PATH={q_script}\n\n"
        'mkdir -p "$LOG_DIR"\n'
        'exec >>"$LOG_FILE" 2>&1\n\n'
        "log_msg() {\n"
        '  printf "[%s] %s\\n" "$(date \'+%Y-%m-%d %H:%M:%S\')" "$1"\n'
        "}\n\n"
        "cleanup_mount() {\n"
        '  if [ -d "$MOUNT_DIR" ]; then\n'
        '    hdiutil detach -force "$MOUNT_DIR" >/dev/null 2>&1 || true\n'
        '    rmdir "$MOUNT_DIR" >/dev/null 2>&1 || true\n'
        "  fi\n"
        "}\n\n"
        "rollback_and_relaunch() {\n"
        '  log_msg "Update failed: $1; rolling back..."\n'
        '  if [ -d "$BACKUP_APP" ]; then\n'
        '    rm -rf "$TARGET_APP" >/dev/null 2>&1 || true\n'
        '    mv "$BACKUP_APP" "$TARGET_APP" >/dev/null 2>&1 || true\n'
        "  fi\n"
        "  cleanup_mount\n"
        f"  unset {' '.join(_STALE_RELAUNCH_ENV_KEYS)}\n"
        '  if [ -d "$TARGET_APP" ]; then\n'
        '    open "$TARGET_APP" >/dev/null 2>&1 || true\n'
        "  fi\n"
        "  exit 1\n"
        "}\n\n"
        'log_msg "Starting LiveCut update helper (pid=$APP_PID, target=$TARGET_APP)"\n\n'
        "i=0\n"
        'while [ "$i" -lt 100 ]; do\n'
        '  if ! kill -0 "$APP_PID" 2>/dev/null; then\n'
        "    break\n"
        "  fi\n"
        "  sleep 0.2\n"
        "  i=$((i + 1))\n"
        "done\n\n"
        'if kill -0 "$APP_PID" 2>/dev/null; then\n'
        '  log_msg "Process $APP_PID still running after 20s; sending SIGTERM"\n'
        '  kill -TERM "$APP_PID" 2>/dev/null || true\n'
        "  sleep 1\n"
        "fi\n\n"
        'if ! mkdir -p "$MOUNT_DIR"; then\n'
        '  rollback_and_relaunch "failed to create mount directory"\n'
        "fi\n\n"
        'if ! hdiutil attach -nobrowse -readonly -mountpoint "$MOUNT_DIR" "$DMG_PATH"; then\n'
        '  rollback_and_relaunch "hdiutil attach failed"\n'
        "fi\n\n"
        'SRC_APP="$MOUNT_DIR/LiveCut.app"\n'
        'if [ ! -d "$SRC_APP" ]; then\n'
        '  rollback_and_relaunch "LiveCut.app not found in mounted DMG"\n'
        "fi\n\n"
        'rm -rf "$BACKUP_APP" >/dev/null 2>&1 || true\n'
        'if [ -e "$TARGET_APP" ]; then\n'
        '  if ! mv "$TARGET_APP" "$BACKUP_APP"; then\n'
        '    rollback_and_relaunch "failed to back up existing app bundle"\n'
        "  fi\n"
        "fi\n\n"
        'if ! ditto "$SRC_APP" "$TARGET_APP"; then\n'
        '  rollback_and_relaunch "ditto copy failed"\n'
        "fi\n\n"
        'xattr -cr "$TARGET_APP" >/dev/null 2>&1 || true\n\n'
        'rm -rf "$BACKUP_APP" >/dev/null 2>&1 || true\n'
        "cleanup_mount\n"
        'rm -f "$DMG_PATH" >/dev/null 2>&1 || true\n'
        'if [ -n "$SCRIPT_PATH" ] && [ -f "$SCRIPT_PATH" ]; then\n'
        '  rm -f "$SCRIPT_PATH" >/dev/null 2>&1 || true\n'
        "fi\n\n"
        f"unset {' '.join(_STALE_RELAUNCH_ENV_KEYS)}\n\n"
        'log_msg "Update applied successfully; launching $TARGET_APP"\n'
        'open "$TARGET_APP"\n'
        "exit 0\n"
    )


async def _run_command(
    *args: str,
    timeout_sec: float = 120.0,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise RuntimeError(f"执行系统命令超时：{args[0]}") from None
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        raise

    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


async def _default_download_dmg(
    url: str,
    part_path: Path,
    on_progress: DownloadProgressFn,
    cancel_event: asyncio.Event,
) -> None:
    if cancel_event.is_set():
        raise UpdateCancelledError("已取消更新下载")

    part_path.parent.mkdir(parents=True, exist_ok=True)
    timeout = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
    started_mono = time.monotonic()

    async with (
        httpx.AsyncClient(follow_redirects=True, trust_env=True, timeout=timeout) as client,
        client.stream("GET", url, headers={"User-Agent": "live-stream-cut-updater"}) as resp,
    ):
        if resp.status_code not in (200, 206):
            log.warning("Update download returned HTTP %d from %s", resp.status_code, url)
            raise RuntimeError("更新包下载失败，请检查网络后重试")

        ctype = (resp.headers.get("Content-Type") or "").lower()
        if ctype.startswith("text/html"):
            log.warning("Update download returned HTML payload from %s", url)
            raise RuntimeError("更新包下载失败，请检查网络后重试")

        total_bytes = _safe_int_or_none(resp.headers.get("Content-Length")) or 0
        downloaded_bytes = 0
        on_progress(0, total_bytes, 0.0)

        with part_path.open("wb") as fh:
            async for chunk in resp.aiter_bytes(chunk_size=_DOWNLOAD_CHUNK_SIZE):
                if cancel_event.is_set():
                    raise UpdateCancelledError("已取消更新下载")
                if not chunk:
                    continue
                fh.write(chunk)
                downloaded_bytes += len(chunk)
                elapsed = max(0.05, time.monotonic() - started_mono)
                speed_bps = downloaded_bytes / elapsed
                on_progress(downloaded_bytes, total_bytes, speed_bps)

    if cancel_event.is_set():
        raise UpdateCancelledError("已取消更新下载")


async def _default_verify_dmg(dmg_path: Path, cancel_event: asyncio.Event) -> None:
    if cancel_event.is_set():
        raise UpdateCancelledError("已取消更新校验")

    rc, _out, err = await _run_command("hdiutil", "verify", str(dmg_path), timeout_sec=180.0)
    if cancel_event.is_set():
        raise UpdateCancelledError("已取消更新校验")
    if rc != 0:
        log.warning("hdiutil verify failed for %s (rc=%d): %s", dmg_path, rc, err)
        raise RuntimeError("更新包下载不完整，已自动删除，请重试")

    mount_dir = dmg_path.parent / f".verify-mount-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    mount_dir.mkdir(parents=True, exist_ok=True)
    attached = False
    try:
        rc, _out, err = await _run_command(
            "hdiutil",
            "attach",
            "-nobrowse",
            "-readonly",
            "-mountpoint",
            str(mount_dir),
            str(dmg_path),
            timeout_sec=120.0,
        )
        if rc != 0:
            log.warning("hdiutil attach verify failed for %s (rc=%d): %s", dmg_path, rc, err)
            raise RuntimeError("更新包校验未通过，请重新下载")
        attached = True

        if cancel_event.is_set():
            raise UpdateCancelledError("已取消更新校验")

        app_in_dmg = mount_dir / "LiveCut.app"
        binary_in_dmg = app_in_dmg / "Contents" / "MacOS" / "LiveCut"
        if not binary_in_dmg.is_file():
            raise RuntimeError("更新包校验未通过，请重新下载")

        rc, _out, err = await _run_command(
            "codesign",
            "--verify",
            "--deep",
            "--strict",
            str(app_in_dmg),
            timeout_sec=120.0,
        )
        if rc != 0:
            log.warning("codesign verify failed for %s (rc=%d): %s", app_in_dmg, rc, err)
            raise RuntimeError("更新包签名校验未通过，请重新下载")
    finally:
        if attached:
            with contextlib.suppress(Exception):
                await _run_command(
                    "hdiutil", "detach", "-force", str(mount_dir), timeout_sec=30.0
                )
        with contextlib.suppress(OSError):
            mount_dir.rmdir()


def _default_spawn_update_helper(script_path: Path) -> None:
    clean_env = {k: v for k, v in os.environ.items() if k not in _STALE_RELAUNCH_ENV_KEYS}
    subprocess.Popen(
        ["/bin/sh", str(script_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=clean_env,
        start_new_session=True,
    )


def prune_obsolete_update_packages(
    updates_dir: Path,
    *,
    keep_names: set[str] | None = None,
) -> int:
    """Delete older update packages (.dmg / .tar.gz / .part), keeping only ``keep_names``."""
    if not updates_dir.is_dir():
        return 0
    keeps = keep_names or set()
    removed = 0
    for entry in list(updates_dir.iterdir()):
        if not entry.is_file() and not entry.is_symlink():
            continue
        if entry.name in keeps:
            continue
        lower = entry.name.lower()
        if lower.endswith(".dmg") or lower.endswith(".tar.gz") or lower.endswith(".part"):
            with contextlib.suppress(OSError):
                entry.unlink()
                removed += 1
    return removed


class AppUpdater:
    """Two-phase macOS in-app self-updater supporting delta hot-patches and full DMG upgrades."""

    def __init__(
        self,
        *,
        events: EventBus | None = None,
        detect_bundle_fn: DetectBundleFn | None = None,
        download_fn: DownloadDmgFn | None = None,
        verify_fn: VerifyDmgFn | None = None,
        spawn_helper_fn: SpawnHelperFn | None = None,
        probe_candidates_fn: ProbeCandidatesFn | None = None,
        restart_delay_sec: float = 0.4,
        progress_emit_interval_sec: float = 0.25,
    ) -> None:
        self._events = events
        self._detect_bundle_fn: DetectBundleFn = detect_bundle_fn or detect_updatable_app_bundle
        self._custom_download_fn = download_fn is not None
        self._download_fn: DownloadDmgFn = download_fn or _default_download_dmg
        self._verify_fn: VerifyDmgFn = verify_fn or _default_verify_dmg
        self._spawn_helper_fn: SpawnHelperFn = spawn_helper_fn or _default_spawn_update_helper
        self._probe_candidates_fn: ProbeCandidatesFn | None = probe_candidates_fn
        self._restart_delay_sec = max(0.0, float(restart_delay_sec))
        self._progress_emit_interval_sec = max(0.05, float(progress_emit_interval_sec))

        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._restart_task: asyncio.Task[None] | None = None
        self._cancel_event = asyncio.Event()
        self._idle_event = asyncio.Event()
        self._idle_event.set()

        self._state: UpdateInstallState = "idle"
        self._target_version: str | None = None
        self._asset_name: str | None = None
        self._update_kind: UpdateKind | None = None
        self._source_label: str | None = None
        self._latest_check: UpdateCheckResponse | None = None
        self._downloaded_bytes: int = 0
        self._total_bytes: int = 0
        self._percent: float = 0.0
        self._speed_bps: float = 0.0
        self._message: str = ""
        self._error: str | None = None

        self._active_part_path: Path | None = None
        self._verified_artifact_path: Path | None = None
        self._verified_data_root: Path | None = None
        self._verified_url: str | None = None
        self._verified_update_kind: UpdateKind | None = None
        self._target_app_bundle: Path | None = None
        self._last_progress_emit_mono: float = 0.0

    def bind_events(self, events: EventBus) -> None:
        """Attach or replace the EventBus used to broadcast ``app_update_progress`` frames."""
        self._events = events

    def set_latest_check(self, check: UpdateCheckResponse | None) -> UpdateInstallStatusModel:
        """Record the latest update check result and drop any superseded staged package."""
        self._latest_check = check
        if check is not None and self._state == "ready_to_restart":
            is_newer_latest = False
            if check.latest_version and self._target_version:
                try:
                    is_newer_latest = parse_semver(check.latest_version) > parse_semver(
                        self._target_version
                    )
                except ValueError:
                    is_newer_latest = (
                        check.latest_version.strip().lstrip("vV")
                        != self._target_version.strip().lstrip("vV")
                    )
            if not check.has_update or is_newer_latest:
                if self._verified_artifact_path is not None:
                    with contextlib.suppress(OSError):
                        self._verified_artifact_path.unlink()
                self._state = "idle"
                self._target_version = None
                self._asset_name = None
                self._update_kind = None
                self._source_label = None
                self._downloaded_bytes = 0
                self._total_bytes = 0
                self._percent = 0.0
                self._speed_bps = 0.0
                self._message = ""
                self._error = None
                self._verified_artifact_path = None
                self._verified_data_root = None
                self._verified_url = None
                self._verified_update_kind = None
        return self._emit_status(force=True)

    @property
    def is_busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def _build_status(self) -> UpdateInstallStatusModel:
        _bundle, can_self_update, self_update_reason = self._detect_bundle_fn()
        return UpdateInstallStatusModel(
            state=self._state,
            can_self_update=can_self_update,
            self_update_reason=self_update_reason,
            target_version=self._target_version,
            asset_name=self._asset_name,
            downloaded_bytes=self._downloaded_bytes,
            total_bytes=self._total_bytes,
            percent=self._percent,
            speed_bps=round(self._speed_bps, 1),
            message=self._message,
            error=self._error,
            update_kind=self._update_kind,
            source_label=self._source_label,
            latest_check=self._latest_check,
        )

    def _emit_status(self, *, force: bool = True) -> UpdateInstallStatusModel:
        now = time.monotonic()
        status = self._build_status()
        if not force and (now - self._last_progress_emit_mono) < self._progress_emit_interval_sec:
            return status
        self._last_progress_emit_mono = now
        if self._events is not None:
            self._events.publish("app_update_progress", ws_console.frame_data(status))
        return status

    def get_status(self) -> UpdateInstallStatusModel:
        """Return current self-updater state along with live bundle capability detection."""
        return self._build_status()

    async def start_install(
        self,
        data_root: Path,
        *,
        download_url: str,
        target_version: str | None = None,
        asset_name: str | None = None,
        update_kind: UpdateKind | None = None,
        expected_sha256: str | None = None,
    ) -> UpdateInstallStatusModel:
        """Phase 1: download and verify the update artifact, stopping at ``ready_to_restart``."""
        async with self._lock:
            if self._state in ("downloading", "verifying", "installing", "restarting") and (
                self.is_busy or self._state in ("installing", "restarting")
            ):
                return self._build_status()

            target_app, can_self_update, self_update_reason = self._detect_bundle_fn()
            if not can_self_update or target_app is None:
                raise RuntimeError(self_update_reason or "当前环境不支持在线自动升级")

            validated_url = validate_update_download_url(download_url)
            url_is_tar_gz = urlsplit(validated_url).path.lower().endswith(".tar.gz")
            resolved_kind: UpdateKind = (
                update_kind if update_kind is not None else ("patch" if url_is_tar_gz else "dmg")
            )
            if resolved_kind == "patch" and not url_is_tar_gz:
                raise ValueError("热更新下载地址必须指向 .tar.gz 增量补丁包")
            if resolved_kind == "dmg" and url_is_tar_gz:
                raise ValueError("完整安装包下载地址必须指向 .dmg 镜像文件")

            normalized_sha: str | None = None
            if expected_sha256 is not None and expected_sha256.strip():
                normalized_sha = normalize_sha256(expected_sha256)
                if normalized_sha is None:
                    raise ValueError("expected_sha256 必须为 64 位十六进制 SHA-256 摘要")

            safe_asset = _sanitize_asset_name(
                asset_name,
                validated_url,
                target_version,
                update_kind=resolved_kind,
            )
            resolved_root = data_root.expanduser().resolve()
            updates_dir = resolved_root / "updates"

            # Idempotent if the exact same update is already downloaded & verified on disk.
            if (
                self._state == "ready_to_restart"
                and self._verified_url == validated_url
                and self._verified_update_kind == resolved_kind
                and self._verified_artifact_path is not None
                and self._verified_artifact_path.is_file()
            ):
                return self._build_status()

            cancel_event = asyncio.Event()
            self._cancel_event = cancel_event
            self._state = "downloading"
            self._target_version = target_version
            self._asset_name = safe_asset
            self._update_kind = resolved_kind
            self._source_label = None
            self._downloaded_bytes = 0
            self._total_bytes = 0
            self._percent = 0.0
            self._speed_bps = 0.0
            self._message = "正在下载更新…"
            self._error = None
            self._active_part_path = updates_dir / f"{safe_asset}.part"
            self._verified_artifact_path = None
            self._verified_data_root = None
            self._verified_url = None
            self._verified_update_kind = None
            self._target_app_bundle = target_app
            self._idle_event.clear()

            loop = asyncio.get_running_loop()
            self._task = loop.create_task(
                self._run_download_and_verify(
                    resolved_root,
                    validated_url=validated_url,
                    safe_asset=safe_asset,
                    target_app=target_app,
                    update_kind=resolved_kind,
                    expected_sha256=normalized_sha,
                    cancel_event=cancel_event,
                ),
                name="app-self-update-download",
            )
            return self._emit_status(force=True)

    async def _verify_artifact(
        self,
        artifact_path: Path,
        *,
        update_kind: UpdateKind,
        expected_sha256: str | None,
        cancel_event: asyncio.Event,
    ) -> None:
        if cancel_event.is_set():
            raise UpdateCancelledError("已取消更新校验")

        if expected_sha256 is not None:
            actual_sha = await asyncio.to_thread(compute_file_sha256, artifact_path)
            if actual_sha != expected_sha256:
                log.warning(
                    "Staged artifact SHA-256 mismatch for %s (expected=%s, actual=%s)",
                    artifact_path,
                    expected_sha256,
                    actual_sha,
                )
                with contextlib.suppress(OSError):
                    artifact_path.unlink()
                raise RuntimeError("更新包下载不完整，已自动删除，请重试")

        if update_kind == "patch":
            await asyncio.to_thread(verify_patch_archive, artifact_path)
        else:
            await self._verify_fn(artifact_path, cancel_event)

    async def _try_reuse_staged_artifact(
        self,
        artifact_path: Path,
        *,
        update_kind: UpdateKind,
        expected_sha256: str | None,
        target_version: str | None,
        cancel_event: asyncio.Event,
    ) -> bool:
        if not artifact_path.is_file():
            return False
        # Require either an explicit SHA-256 or a version-scoped asset name before trusting cache.
        version_in_name = bool(
            target_version and target_version.strip().lstrip("vV") in artifact_path.name
        )
        if expected_sha256 is None and not version_in_name:
            return False
        try:
            await self._verify_artifact(
                artifact_path,
                update_kind=update_kind,
                expected_sha256=expected_sha256,
                cancel_event=cancel_event,
            )
            return True
        except (asyncio.CancelledError, UpdateCancelledError):
            raise
        except Exception as exc:  # noqa: BLE001
            log.info(
                "Staged update artifact %s failed verification (%s); redownloading",
                artifact_path,
                exc,
            )
            with contextlib.suppress(OSError):
                artifact_path.unlink()
            return False

    async def _run_download_and_verify(
        self,
        data_root: Path,
        *,
        validated_url: str,
        safe_asset: str,
        target_app: Path,
        update_kind: UpdateKind,
        expected_sha256: str | None,
        cancel_event: asyncio.Event,
    ) -> None:
        current_task = asyncio.current_task()
        updates_dir = data_root / "updates"
        part_path = updates_dir / f"{safe_asset}.part"
        artifact_path = updates_dir / safe_asset
        def _on_progress(downloaded: int, total: int, speed_bps: float) -> None:
            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                return
            self._downloaded_bytes = max(0, int(downloaded))
            self._total_bytes = max(0, int(total))
            if self._total_bytes > 0:
                pct = round(self._downloaded_bytes * 100.0 / self._total_bytes, 1)
                self._percent = min(100.0, pct)
                self._message = f"正在下载更新（{self._percent:.0f}%）…"
            else:
                self._percent = 0.0
                self._message = "正在下载更新…"
            self._speed_bps = max(0.0, float(speed_bps))
            self._emit_status(force=False)

        try:
            updates_dir.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(
                prune_obsolete_update_packages,
                updates_dir,
                keep_names={safe_asset, part_path.name},
            )

            # Fast path: reuse already-staged valid artifact for this target_version.
            reused = await self._try_reuse_staged_artifact(
                artifact_path,
                update_kind=update_kind,
                expected_sha256=expected_sha256,
                target_version=self._target_version,
                cancel_event=cancel_event,
            )
            if reused:
                await asyncio.to_thread(
                    prune_obsolete_update_packages,
                    updates_dir,
                    keep_names={safe_asset},
                )
                final_size = artifact_path.stat().st_size
                self._active_part_path = None
                self._source_label = "本地缓存"
                self._downloaded_bytes = final_size
                self._total_bytes = final_size
                self._verified_artifact_path = artifact_path
                self._verified_data_root = data_root
                self._verified_url = validated_url
                self._verified_update_kind = update_kind
                self._target_app_bundle = target_app
                self._state = "ready_to_restart"
                self._percent = 100.0
                self._speed_bps = 0.0
                self._error = None
                self._message = "新版本已就绪"
                if self._task is current_task:
                    self._task = None
                self._emit_status(force=True)
                return

            candidates = build_release_download_candidates(
                validated_url,
                expected_sha256=expected_sha256,
            )
            if len(candidates) > 1:
                if self._probe_candidates_fn is not None:
                    candidates = await self._probe_candidates_fn(candidates)
                elif not self._custom_download_fn:
                    candidates = await _default_probe_download_candidates(candidates)

            last_exc: Exception | None = None
            downloaded_ok = False
            for source_label, candidate_url in candidates:
                if cancel_event.is_set() or self._cancel_event is not cancel_event:
                    raise UpdateCancelledError("已取消更新下载")

                self._source_label = source_label
                self._downloaded_bytes = 0
                self._total_bytes = 0
                self._percent = 0.0
                self._speed_bps = 0.0
                self._message = "正在下载更新…"
                self._emit_status(force=True)

                with contextlib.suppress(OSError):
                    if part_path.exists():
                        part_path.unlink()

                try:
                    await self._download_fn(candidate_url, part_path, _on_progress, cancel_event)
                    if cancel_event.is_set() or self._cancel_event is not cancel_event:
                        raise UpdateCancelledError("已取消更新下载")
                    if not part_path.is_file() or part_path.stat().st_size == 0:
                        raise RuntimeError("更新包下载不完整，已自动删除，请重试")

                    if expected_sha256 is not None:
                        actual_sha = await asyncio.to_thread(compute_file_sha256, part_path)
                        if actual_sha != expected_sha256:
                            log.warning(
                                "Update SHA-256 mismatch via %s (expected=%s, actual=%s)",
                                source_label,
                                expected_sha256,
                                actual_sha,
                            )
                            raise RuntimeError("更新包下载不完整，已自动删除，请重试")

                    downloaded_ok = True
                    break
                except (asyncio.CancelledError, UpdateCancelledError):
                    raise
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    with contextlib.suppress(OSError):
                        part_path.unlink()
                    log.warning(
                        "Update download via %s (%s) failed: %s; trying next source",
                        source_label,
                        candidate_url,
                        exc,
                    )

            if not downloaded_ok:
                if isinstance(last_exc, RuntimeError) and "更新包" in str(last_exc):
                    raise last_exc
                raise RuntimeError("更新包下载失败，请检查网络后重试")

            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                raise UpdateCancelledError("已取消更新下载")

            os.replace(part_path, artifact_path)
            self._active_part_path = None
            final_size = artifact_path.stat().st_size
            self._downloaded_bytes = max(self._downloaded_bytes, final_size)
            if self._total_bytes <= 0:
                self._total_bytes = final_size

            # Transition to verifying
            self._state = "verifying"
            self._percent = 100.0
            self._speed_bps = 0.0
            self._message = "正在校验更新包…"
            self._emit_status(force=True)

            await self._verify_artifact(
                artifact_path,
                update_kind=update_kind,
                expected_sha256=expected_sha256,
                cancel_event=cancel_event,
            )

            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                raise UpdateCancelledError("已取消更新校验")

            await asyncio.to_thread(
                prune_obsolete_update_packages,
                updates_dir,
                keep_names={safe_asset},
            )

            # Phase 1 complete: wait for explicit user confirmation before applying/restarting!
            self._verified_artifact_path = artifact_path
            self._verified_data_root = data_root
            self._verified_url = validated_url
            self._verified_update_kind = update_kind
            self._target_app_bundle = target_app
            self._state = "ready_to_restart"
            self._percent = 100.0
            self._speed_bps = 0.0
            self._error = None
            self._message = "新版本已就绪"
            if self._task is current_task:
                self._task = None
            self._emit_status(force=True)
        except (asyncio.CancelledError, UpdateCancelledError) as exc:
            with contextlib.suppress(OSError):
                part_path.unlink()
            self._active_part_path = None
            is_current = self._cancel_event is cancel_event
            if self._task is current_task:
                self._task = None
            if is_current:
                already_cancelled = self._state == "cancelled"
                self._state = "cancelled"
                self._speed_bps = 0.0
                self._message = "已取消更新下载"
                self._error = None
                if not already_cancelled:
                    self._emit_status(force=True)
            if isinstance(exc, asyncio.CancelledError):
                raise
        except Exception as exc:  # noqa: BLE001
            with contextlib.suppress(OSError):
                part_path.unlink()
            self._active_part_path = None
            is_current = self._cancel_event is cancel_event
            if self._task is current_task:
                self._task = None
            if is_current:
                if cancel_event.is_set():
                    already_cancelled = self._state == "cancelled"
                    self._state = "cancelled"
                    self._speed_bps = 0.0
                    self._message = "已取消更新下载"
                    self._error = None
                    if not already_cancelled:
                        self._emit_status(force=True)
                else:
                    log.warning("App self-update failed during download/verify: %s", exc)
                    was_verifying = self._state == "verifying"
                    if was_verifying:
                        with contextlib.suppress(OSError):
                            artifact_path.unlink()
                    self._state = "failed"
                    self._speed_bps = 0.0
                    raw_msg = str(exc)
                    friendly_err = (
                        raw_msg
                        if isinstance(exc, RuntimeError) and raw_msg.startswith("更新包")
                        else (
                            "更新包下载不完整，已自动删除，请重试"
                            if was_verifying
                            else "更新失败，请检查网络后重试"
                        )
                    )
                    self._error = friendly_err
                    self._message = friendly_err
                    self._emit_status(force=True)
        finally:
            if self._task is current_task:
                self._task = None
            if not self.is_busy:
                self._idle_event.set()

    async def apply_update(
        self,
        data_root: Path,
        *,
        request_quit: Callable[[], None] | None = None,
    ) -> UpdateInstallStatusModel:
        """Phase 2: stage overlay (patch) or spawn DMG swap helper, then trigger restart."""
        async with self._lock:
            if self._state in ("installing", "restarting"):
                return self._build_status()

            if (
                self._state != "ready_to_restart"
                or self._verified_artifact_path is None
                or not self._verified_artifact_path.is_file()
            ):
                raise RuntimeError("尚未有已校验就绪的更新包，请先下载更新")

            target_app, can_self_update, self_update_reason = self._detect_bundle_fn()
            if not can_self_update or target_app is None:
                raise RuntimeError(self_update_reason or "当前环境不支持在线自动升级")

            artifact_path = self._verified_artifact_path
            update_kind: UpdateKind = self._verified_update_kind or "dmg"
            effective_root = (self._verified_data_root or data_root).expanduser().resolve()
            updates_dir = effective_root / "updates"
            updates_dir.mkdir(parents=True, exist_ok=True)

            self._state = "installing"
            self._speed_bps = 0.0
            self._error = None
            self._message = "正在安装更新，即将重启…"
            self._emit_status(force=True)

            try:
                wait_pid = resolve_host_app_pid()
                if update_kind == "patch":
                    raw_version = (self._target_version or "").strip().lstrip("vV")
                    if not raw_version:
                        raise RuntimeError("缺少热更新目标版本号")
                    parse_semver(raw_version)

                    overlay_root = effective_root / "overlay"
                    overlay_root.mkdir(parents=True, exist_ok=True)
                    staging_dir = overlay_root / f"v{raw_version}.staging"
                    final_dir = overlay_root / f"v{raw_version}"

                    await asyncio.to_thread(safe_extract_patch_archive, artifact_path, staging_dir)

                    old_backup: Path | None = None
                    if final_dir.exists():
                        old_backup = overlay_root / f"v{raw_version}.old.{uuid.uuid4().hex[:8]}"
                        os.replace(final_dir, old_backup)
                    try:
                        os.replace(staging_dir, final_dir)
                    except Exception:
                        if old_backup is not None and old_backup.exists():
                            with contextlib.suppress(OSError):
                                os.replace(old_backup, final_dir)
                        raise
                    finally:
                        if old_backup is not None and old_backup.exists():
                            shutil.rmtree(old_backup, ignore_errors=True)

                    stage_overlay_activation(
                        effective_root,
                        version=raw_version,
                        overlay_dir=final_dir,
                        runtime_abi=CURRENT_RUNTIME_ABI,
                    )
                    with contextlib.suppress(OSError):
                        artifact_path.unlink()

                    script_path = updates_dir / "relaunch_overlay.sh"
                    script_content = render_relaunch_script(
                        wait_pid,
                        target_app,
                        logs_dir(effective_root) / "updater.log",
                        script_path=script_path,
                    )
                else:
                    script_path = updates_dir / "apply_update.sh"
                    script_content = render_apply_update_script(
                        pid=wait_pid,
                        dmg_path=artifact_path,
                        target_app=target_app,
                        log_file=logs_dir(effective_root) / "updater.log",
                        script_path=script_path,
                    )

                script_path.write_text(script_content, encoding="utf-8")
                os.chmod(script_path, 0o700)
                self._spawn_helper_fn(script_path)
            except Exception as exc:  # noqa: BLE001
                log.exception("Failed to apply update / spawn helper: %s", exc)
                self._state = "failed"
                self._error = "安装更新失败，请重试"
                self._message = "安装更新失败，请重试"
                self._emit_status(force=True)
                raise RuntimeError("安装更新失败，请重试") from exc

            self._state = "restarting"
            self._message = "新版本已就绪，正在重启 LiveCut…"
            self._error = None
            status = self._emit_status(force=True)

            loop = asyncio.get_running_loop()
            self._restart_task = loop.create_task(
                self._trigger_delayed_quit(request_quit),
                name="app-self-update-restart",
            )
            return status

    async def _trigger_delayed_quit(self, request_quit: Callable[[], None] | None) -> None:
        if self._restart_delay_sec > 0:
            await asyncio.sleep(self._restart_delay_sec)
        if request_quit is not None:
            request_quit()
            return
        self_pid = os.getpid()
        host_pid = resolve_host_app_pid()
        if host_pid != self_pid:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(host_pid, signal.SIGTERM)
        else:
            os.kill(self_pid, signal.SIGTERM)

    async def cancel_install(self) -> UpdateInstallStatusModel:
        """Cancel an in-flight download/verify (or discard a staged artifact if requested)."""
        task_to_wait: asyncio.Task[None] | None = None
        part_to_remove: Path | None = None

        async with self._lock:
            if self._state in ("installing", "restarting"):
                return self._build_status()

            task = self._task
            part_to_remove = self._active_part_path
            if task is not None and not task.done():
                self._cancel_event.set()
                self._state = "cancelled"
                self._speed_bps = 0.0
                self._message = "已取消更新下载"
                self._error = None
                self._task = None
                self._active_part_path = None
                task.cancel()
                task_to_wait = task
            elif self._state == "ready_to_restart":
                if self._verified_artifact_path is not None:
                    with contextlib.suppress(OSError):
                        self._verified_artifact_path.unlink()
                self._verified_artifact_path = None
                self._verified_data_root = None
                self._verified_url = None
                self._verified_update_kind = None
                self._state = "cancelled"
                self._speed_bps = 0.0
                self._message = "已取消待安装的更新"
                self._error = None
                return self._emit_status(force=True)
            else:
                return self._build_status()

        if task_to_wait is not None:
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(task_to_wait, timeout=3.0)
        if part_to_remove is not None:
            with contextlib.suppress(OSError):
                part_to_remove.unlink()
        self._idle_event.set()
        return self._emit_status(force=True)

    async def wait_idle(self, timeout_sec: float | None = None) -> None:
        """Wait until any active download/verify task finishes or cancels."""
        if timeout_sec is not None:
            await asyncio.wait_for(self._idle_event.wait(), timeout=timeout_sec)
        else:
            await self._idle_event.wait()

    async def shutdown(self) -> None:
        """Cancel and drain active update tasks during application shutdown."""
        task = self._task
        restart_task = self._restart_task
        part_path = self._active_part_path
        self._cancel_event.set()
        self._task = None
        self._restart_task = None
        self._active_part_path = None

        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(task, timeout=3.0)
        if restart_task is not None and not restart_task.done():
            restart_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(restart_task, timeout=1.0)
        if part_path is not None:
            with contextlib.suppress(OSError):
                part_path.unlink()
        self._idle_event.set()


async def _default_http_get(
    url: str,
    headers: Mapping[str, str],
    timeout_sec: float,
) -> HttpJsonResult:
    """GET JSON via httpx while preserving system proxy settings (``trust_env=True``)."""
    timeout = httpx.Timeout(timeout_sec)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout, trust_env=True) as client:
        resp = await client.get(url, headers=dict(headers))
        payload: Any = None
        if resp.content:
            try:
                payload = resp.json()
            except ValueError:
                payload = None
        return HttpJsonResult(status_code=resp.status_code, payload=payload, text=resp.text)


def _safe_int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None


async def check_github_release(
    repo: str,
    current_version: str,
    *,
    timeout_sec: float = 10.0,
    http_get: HttpGetFn | None = None,
) -> UpdateCheckResponse:
    """Query GitHub Releases ``/latest`` and report delta patch / DMG update availability."""
    _bundle, can_self_update, self_update_reason = detect_updatable_app_bundle()

    cleaned_repo = repo.strip()
    if not cleaned_repo:
        return UpdateCheckResponse(
            configured=False,
            repo="",
            current_version=current_version,
            has_update=False,
            message="尚未配置 GitHub 更新仓库",
            can_self_update=can_self_update,
            self_update_reason=self_update_reason,
        )

    if ".." in cleaned_repo or not _GITHUB_REPO_RE.match(cleaned_repo):
        return UpdateCheckResponse(
            configured=False,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="GitHub 更新仓库格式无效（应为 owner/repo）",
            error="invalid_repo",
            can_self_update=can_self_update,
            self_update_reason=self_update_reason,
        )

    url = f"https://api.github.com/repos/{cleaned_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"live-stream-cut/{current_version}",
    }
    getter = http_get or _default_http_get

    try:
        res = await getter(url, headers, max(0.5, float(timeout_sec)))
    except (httpx.TimeoutException, TimeoutError):
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="检查更新超时，请检查网络连接或代理设置",
            error="timeout",
            can_self_update=can_self_update,
            self_update_reason=self_update_reason,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("GitHub release check failed for %s: %s", cleaned_repo, exc)
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="检查更新失败，请检查网络后重试",
            error="network_error",
            can_self_update=can_self_update,
            self_update_reason=self_update_reason,
        )

    if res.status_code == 404:
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="该仓库尚未发布 Release 版本",
            can_self_update=can_self_update,
            self_update_reason=self_update_reason,
        )

    if res.status_code == 403:
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="暂时无法检查更新，请稍后再试",
            error="forbidden_or_rate_limited",
            can_self_update=can_self_update,
            self_update_reason=self_update_reason,
        )

    if res.status_code != 200 or not isinstance(res.payload, Mapping):
        return UpdateCheckResponse(
            configured=True,
            repo=cleaned_repo,
            current_version=current_version,
            has_update=False,
            message="检查更新失败，请稍后重试",
            error=f"http_{res.status_code}",
            can_self_update=can_self_update,
            self_update_reason=self_update_reason,
        )

    payload: Mapping[str, Any] = res.payload
    raw_tag = str(payload.get("tag_name") or "").strip()
    latest_version = raw_tag.lstrip("vV") if raw_tag else None
    release_name = str(payload.get("name") or raw_tag or "").strip()
    release_notes = str(payload.get("body") or "").strip()
    release_url = str(payload.get("html_url") or "").strip() or None
    published_at = str(payload.get("published_at") or "").strip() or None

    raw_assets = payload.get("assets")
    assets_seq: Sequence[Any] = raw_assets if isinstance(raw_assets, Sequence) else ()
    selected_asset = select_macos_dmg_asset(assets_seq)
    manifest_asset = select_manifest_asset(assets_seq)
    patch_asset = select_patch_asset(assets_seq)

    download_url = (
        str(selected_asset.get("browser_download_url") or "").strip()
        if selected_asset is not None
        else None
    ) or None
    asset_name = (
        str(selected_asset.get("name") or "").strip() if selected_asset is not None else None
    ) or None
    asset_size = (
        _safe_int_or_none(selected_asset.get("size")) if selected_asset is not None else None
    )

    has_update = False
    if raw_tag:
        try:
            has_update = parse_semver(raw_tag) > parse_semver(current_version)
        except ValueError:
            has_update = (
                latest_version is not None and latest_version != current_version.lstrip("vV")
            )

    update_kind: UpdateKind = "dmg"
    patch_url: str | None = None
    patch_asset_name: str | None = None
    patch_size_bytes: int | None = None
    patch_sha256: str | None = None
    dmg_sha256: str | None = None
    runtime_abi: str | None = None

    if manifest_asset is not None:
        manifest_url = str(manifest_asset.get("browser_download_url") or "").strip()
        if manifest_url:
            manifest_headers = {
                "Accept": "application/json",
                "User-Agent": f"live-stream-cut/{current_version}",
            }
            try:
                manifest_res = await getter(manifest_url, manifest_headers, 5.0)
            except Exception as exc:  # noqa: BLE001
                log.debug("Failed to fetch release manifest %s: %s", manifest_url, exc)
                manifest_res = None

            if (
                manifest_res is not None
                and manifest_res.status_code == 200
                and isinstance(manifest_res.payload, Mapping)
            ):
                m_payload: Mapping[str, Any] = manifest_res.payload
                runtime_abi = str(m_payload.get("runtime_abi") or "").strip() or None

                dmg_section = m_payload.get("dmg")
                if isinstance(dmg_section, Mapping):
                    dmg_sha256 = normalize_sha256(str(dmg_section.get("sha256") or ""))
                elif m_payload.get("dmg_sha256"):
                    dmg_sha256 = normalize_sha256(str(m_payload.get("dmg_sha256") or ""))

                manifest_patch_sha: str | None = None
                manifest_patch_size: int | None = None
                patch_section = m_payload.get("patch")
                if isinstance(patch_section, Mapping):
                    manifest_patch_sha = normalize_sha256(str(patch_section.get("sha256") or ""))
                    manifest_patch_size = _safe_int_or_none(patch_section.get("size"))
                elif m_payload.get("patch_sha256"):
                    manifest_patch_sha = normalize_sha256(str(m_payload.get("patch_sha256") or ""))

                if (
                    runtime_abi == CURRENT_RUNTIME_ABI
                    and patch_asset is not None
                    and manifest_patch_sha is not None
                ):
                    candidate_patch_url = str(
                        patch_asset.get("browser_download_url") or ""
                    ).strip()
                    if candidate_patch_url:
                        update_kind = "patch"
                        patch_url = candidate_patch_url
                        patch_asset_name = str(patch_asset.get("name") or "").strip() or None
                        patch_size_bytes = (
                            _safe_int_or_none(patch_asset.get("size")) or manifest_patch_size
                        )
                        patch_sha256 = manifest_patch_sha

    if has_update:
        message = f"发现新版本 {raw_tag or latest_version}"
    elif latest_version:
        message = f"当前已是最新版本（v{current_version.lstrip('vV')}）"
    else:
        message = "未读取到最新版本号"

    return UpdateCheckResponse(
        configured=True,
        repo=cleaned_repo,
        current_version=current_version,
        latest_version=latest_version,
        has_update=has_update,
        release_name=release_name,
        release_notes=release_notes,
        release_url=release_url,
        download_url=download_url,
        asset_name=asset_name,
        asset_size_bytes=asset_size,
        published_at=published_at,
        message=message,
        error=None,
        can_self_update=can_self_update,
        self_update_reason=self_update_reason,
        update_kind=update_kind,
        patch_url=patch_url,
        patch_asset_name=patch_asset_name,
        patch_size_bytes=patch_size_bytes,
        patch_sha256=patch_sha256,
        dmg_sha256=dmg_sha256,
        runtime_abi=runtime_abi,
    )
