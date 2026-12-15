"""GitHub Releases update checker and two-phase macOS in-app self-updater."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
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
)

log = logging.getLogger("updater")

_SEMVER_RE = re.compile(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_ASSET_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ALLOWED_EXACT_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_DOWNLOAD_CHUNK_SIZE = 131_072
_SELF_UPDATE_TARGET_ENV = "LIVE_CUT_SELF_UPDATE_TARGET_APP"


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


def validate_update_download_url(raw_url: str) -> str:
    """Strictly allow only trusted GitHub Releases ``https://`` ``.dmg`` download URLs."""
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

    if not parsed.path.lower().endswith(".dmg"):
        raise ValueError("升级包下载地址必须指向 .dmg 镜像文件")

    return raw_url


def _sanitize_dmg_asset_name(
    asset_name: str | None,
    download_url: str,
    target_version: str | None = None,
) -> str:
    candidate = ""
    if asset_name and asset_name.strip():
        candidate = Path(asset_name.strip()).name
    else:
        url_path = unquote(urlsplit(download_url).path)
        candidate = Path(url_path).name

    cleaned = _SAFE_ASSET_CHARS_RE.sub("_", candidate).strip("._-")
    if not cleaned:
        ver_slug = _SAFE_ASSET_CHARS_RE.sub("_", (target_version or "").strip()).strip("._-")
        cleaned = f"LiveCut-{ver_slug}.dmg" if ver_slug else "LiveCut-update.dmg"
    if not cleaned.lower().endswith(".dmg"):
        cleaned = f"{cleaned}.dmg"
    return cleaned[:200]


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
        if resp.status_code != 200:
            raise RuntimeError(f"下载升级包失败（HTTP {resp.status_code}）")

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
        raise RuntimeError(f"DMG 镜像完整性校验失败：{err or f'exit code {rc}'}")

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
            raise RuntimeError(f"挂载 DMG 校验失败：{err or f'exit code {rc}'}")
        attached = True

        if cancel_event.is_set():
            raise UpdateCancelledError("已取消更新校验")

        app_in_dmg = mount_dir / "LiveCut.app"
        binary_in_dmg = app_in_dmg / "Contents" / "MacOS" / "LiveCut"
        if not binary_in_dmg.is_file():
            raise RuntimeError("安装包内缺少有效的 LiveCut.app 可执行文件")

        rc, _out, err = await _run_command(
            "codesign",
            "--verify",
            "--deep",
            "--strict",
            str(app_in_dmg),
            timeout_sec=120.0,
        )
        if rc != 0:
            raise RuntimeError(f"安装包签名校验失败：{err or f'exit code {rc}'}")
    finally:
        if attached:
            with contextlib.suppress(Exception):
                await _run_command(
                    "hdiutil", "detach", "-force", str(mount_dir), timeout_sec=30.0
                )
        with contextlib.suppress(OSError):
            mount_dir.rmdir()


def _default_spawn_update_helper(script_path: Path) -> None:
    subprocess.Popen(
        ["/bin/sh", str(script_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


class AppUpdater:
    """Two-phase macOS in-app self-updater: download+verify first, apply+restart on user confirm."""

    def __init__(
        self,
        *,
        events: EventBus | None = None,
        detect_bundle_fn: DetectBundleFn | None = None,
        download_fn: DownloadDmgFn | None = None,
        verify_fn: VerifyDmgFn | None = None,
        spawn_helper_fn: SpawnHelperFn | None = None,
        restart_delay_sec: float = 0.4,
        progress_emit_interval_sec: float = 0.25,
    ) -> None:
        self._events = events
        self._detect_bundle_fn: DetectBundleFn = detect_bundle_fn or detect_updatable_app_bundle
        self._download_fn: DownloadDmgFn = download_fn or _default_download_dmg
        self._verify_fn: VerifyDmgFn = verify_fn or _default_verify_dmg
        self._spawn_helper_fn: SpawnHelperFn = spawn_helper_fn or _default_spawn_update_helper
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
        self._downloaded_bytes: int = 0
        self._total_bytes: int = 0
        self._percent: float = 0.0
        self._speed_bps: float = 0.0
        self._message: str = ""
        self._error: str | None = None

        self._active_part_path: Path | None = None
        self._verified_dmg_path: Path | None = None
        self._verified_data_root: Path | None = None
        self._verified_url: str | None = None
        self._target_app_bundle: Path | None = None
        self._last_progress_emit_mono: float = 0.0

    def bind_events(self, events: EventBus) -> None:
        """Attach or replace the EventBus used to broadcast ``app_update_progress`` frames."""
        self._events = events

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
    ) -> UpdateInstallStatusModel:
        """Phase 1: download and verify the macOS DMG, stopping at ``ready_to_restart``."""
        async with self._lock:
            if self._state in ("downloading", "verifying", "installing", "restarting") and (
                self.is_busy or self._state in ("installing", "restarting")
            ):
                return self._build_status()

            target_app, can_self_update, self_update_reason = self._detect_bundle_fn()
            if not can_self_update or target_app is None:
                raise RuntimeError(self_update_reason or "当前环境不支持在线自动升级")

            validated_url = validate_update_download_url(download_url)
            safe_asset = _sanitize_dmg_asset_name(asset_name, validated_url, target_version)
            resolved_root = data_root.expanduser().resolve()
            updates_dir = resolved_root / "updates"

            # Idempotent if the exact same update is already downloaded & verified on disk.
            if (
                self._state == "ready_to_restart"
                and self._verified_url == validated_url
                and self._verified_dmg_path is not None
                and self._verified_dmg_path.is_file()
            ):
                return self._build_status()

            cancel_event = asyncio.Event()
            self._cancel_event = cancel_event
            self._state = "downloading"
            self._target_version = target_version
            self._asset_name = safe_asset
            self._downloaded_bytes = 0
            self._total_bytes = 0
            self._percent = 0.0
            self._speed_bps = 0.0
            self._message = "正在准备下载新版本安装包…"
            self._error = None
            self._active_part_path = updates_dir / f"{safe_asset}.part"
            self._verified_dmg_path = None
            self._verified_data_root = None
            self._verified_url = None
            self._target_app_bundle = target_app
            self._idle_event.clear()

            loop = asyncio.get_running_loop()
            self._task = loop.create_task(
                self._run_download_and_verify(
                    resolved_root,
                    validated_url=validated_url,
                    safe_asset=safe_asset,
                    target_app=target_app,
                    cancel_event=cancel_event,
                ),
                name="app-self-update-download",
            )
            return self._emit_status(force=True)

    async def _run_download_and_verify(
        self,
        data_root: Path,
        *,
        validated_url: str,
        safe_asset: str,
        target_app: Path,
        cancel_event: asyncio.Event,
    ) -> None:
        current_task = asyncio.current_task()
        updates_dir = data_root / "updates"
        part_path = updates_dir / f"{safe_asset}.part"
        dmg_path = updates_dir / safe_asset

        def _on_progress(downloaded: int, total: int, speed_bps: float) -> None:
            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                return
            self._downloaded_bytes = max(0, int(downloaded))
            self._total_bytes = max(0, int(total))
            if self._total_bytes > 0:
                pct = round(self._downloaded_bytes * 100.0 / self._total_bytes, 1)
                self._percent = min(100.0, pct)
                self._message = f"正在下载新版本安装包（{self._percent:.1f}%）…"
            else:
                self._percent = 0.0
                self._message = "正在下载新版本安装包…"
            self._speed_bps = max(0.0, float(speed_bps))
            self._emit_status(force=False)

        try:
            updates_dir.mkdir(parents=True, exist_ok=True)
            await self._download_fn(validated_url, part_path, _on_progress, cancel_event)

            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                raise UpdateCancelledError("已取消更新下载")

            if not part_path.is_file():
                raise RuntimeError("下载完成后未找到安装包文件")

            os.replace(part_path, dmg_path)
            self._active_part_path = None
            final_size = dmg_path.stat().st_size
            self._downloaded_bytes = max(self._downloaded_bytes, final_size)
            if self._total_bytes <= 0:
                self._total_bytes = final_size

            # Transition to verifying
            self._state = "verifying"
            self._percent = 100.0
            self._speed_bps = 0.0
            self._message = "正在校验安装包完整性与签名…"
            self._emit_status(force=True)

            await self._verify_fn(dmg_path, cancel_event)

            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                raise UpdateCancelledError("已取消更新校验")

            # Phase 1 complete: wait for explicit user confirmation before applying/restarting!
            self._verified_dmg_path = dmg_path
            self._verified_data_root = data_root
            self._verified_url = validated_url
            self._target_app_bundle = target_app
            self._state = "ready_to_restart"
            self._percent = 100.0
            self._speed_bps = 0.0
            self._error = None
            self._message = "新版本已下载并校验完成，可立即重启生效，或稍后再重启"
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
                    self._state = "failed"
                    self._speed_bps = 0.0
                    self._error = str(exc)
                    self._message = f"更新失败：{exc}"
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
        """Phase 2: spawn detached swap helper and trigger graceful restart after user confirms."""
        async with self._lock:
            if self._state in ("installing", "restarting"):
                return self._build_status()

            if (
                self._state != "ready_to_restart"
                or self._verified_dmg_path is None
                or not self._verified_dmg_path.is_file()
            ):
                raise RuntimeError("尚未有已校验就绪的更新包，请先下载更新")

            target_app, can_self_update, self_update_reason = self._detect_bundle_fn()
            if not can_self_update or target_app is None:
                raise RuntimeError(self_update_reason or "当前环境不支持在线自动升级")

            dmg_path = self._verified_dmg_path
            effective_root = (self._verified_data_root or data_root).expanduser().resolve()
            updates_dir = effective_root / "updates"
            updates_dir.mkdir(parents=True, exist_ok=True)

            self._state = "installing"
            self._speed_bps = 0.0
            self._error = None
            self._message = "正在准备替换应用包并重启…"
            self._emit_status(force=True)

            script_path = updates_dir / "apply_update.sh"
            script_content = render_apply_update_script(
                pid=os.getpid(),
                dmg_path=dmg_path,
                target_app=target_app,
                log_file=logs_dir(effective_root) / "updater.log",
                script_path=script_path,
            )
            try:
                script_path.write_text(script_content, encoding="utf-8")
                os.chmod(script_path, 0o700)
                self._spawn_helper_fn(script_path)
            except Exception as exc:  # noqa: BLE001
                log.exception("Failed to spawn apply_update helper: %s", exc)
                self._state = "failed"
                self._error = str(exc)
                self._message = f"启动更新安装程序失败：{exc}"
                self._emit_status(force=True)
                raise RuntimeError(f"启动更新安装程序失败：{exc}") from exc

            self._state = "restarting"
            self._message = "更新已就绪，正在重启 LiveCut..."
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
        else:
            os.kill(os.getpid(), signal.SIGTERM)

    async def cancel_install(self) -> UpdateInstallStatusModel:
        """Cancel an in-flight download/verify (or discard a staged DMG if requested)."""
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
                if self._verified_dmg_path is not None:
                    with contextlib.suppress(OSError):
                        self._verified_dmg_path.unlink()
                self._verified_dmg_path = None
                self._verified_data_root = None
                self._verified_url = None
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
    """Query GitHub Releases ``/latest`` and report update availability without raising 500."""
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
            message=f"检查更新失败：{exc}",
            error=str(exc),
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
            message="GitHub API 访问受限（可能触发频率限制或仓库为私有）",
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
            message=f"检查更新失败（GitHub API 返回 HTTP {res.status_code}）",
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
    selected_asset = (
        select_macos_dmg_asset(raw_assets) if isinstance(raw_assets, Sequence) else None
    )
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
    )
