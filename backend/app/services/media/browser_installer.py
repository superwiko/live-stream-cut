"""One-click bundled Playwright Chromium installer with live progress broadcast."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from app.core.events import EventBus
from app.core.paths import DetectedBrowser, browsers_dir, detect_browser
from app.schemas import ws_console
from app.schemas.models import BrowserInstallState, BrowserInstallStatusModel

log = logging.getLogger("browser_installer")

ESTIMATED_CHROMIUM_SIZE_MB = 160
PLAYWRIGHT_CHINA_MIRROR_HOST = "https://npmmirror.com/mirrors/playwright"
_PERCENT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")

ProgressCallback = Callable[[float, str], None]
BrowserInstallFn = Callable[[Path, ProgressCallback, asyncio.Event], Awaitable[None]]
DetectBrowserFn = Callable[[Path | None], DetectedBrowser | None]


class BrowserInstallCancelledError(RuntimeError):
    """Raised internally when an in-flight Chromium installation is cancelled."""


def detect_available_browser(
    data_root: Path | None = None,
    *,
    system_name: str | None = None,
) -> DetectedBrowser | None:
    """Detect an available Chromium-family browser (Chrome > Edge > bundled Chromium)."""
    return detect_browser(data_root, system_name=system_name)


def resolve_playwright_driver_cmd() -> list[str]:
    """Build ``[driver_exec, (driver_cli,) 'install', 'chromium']`` via Playwright's driver API.

    Never assumes ``sys.executable`` is a Python interpreter so PyInstaller bundles work reliably.
    """
    from playwright._impl._driver import compute_driver_executable

    raw: Any = compute_driver_executable()
    if isinstance(raw, (tuple, list)):
        parts = [str(item) for item in raw if str(item).strip()]
    else:
        single = str(raw).strip()
        parts = [single] if single else []

    if not parts:
        log.warning("Unable to locate Playwright driver executable")
        raise RuntimeError("直播间读取组件安装失败，请重新安装 LiveCut")
    return [*parts, "install", "chromium"]


def extract_progress_percent(line: str) -> float | None:
    """Extract the last percentage value (0..100) from a Playwright CLI progress line."""
    matches = _PERCENT_RE.findall(line)
    if not matches:
        return None
    try:
        value = float(matches[-1])
    except ValueError:
        return None
    return max(0.0, min(100.0, round(value, 1)))


async def _reap_process(proc: asyncio.subprocess.Process, *, grace_sec: float = 2.0) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_sec)
        return
    except TimeoutError:
        pass
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()


async def _run_playwright_install_once(
    cmd: list[str],
    *,
    env: dict[str, str],
    source_label: str,
    on_progress: ProgressCallback,
    cancel_event: asyncio.Event,
) -> None:
    on_progress(0.0, "正在准备下载直播间读取组件…")
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )

    async def _watch_cancel() -> None:
        await cancel_event.wait()
        await _reap_process(proc)

    cancel_watcher = asyncio.create_task(_watch_cancel(), name="browser-install-cancel-watcher")
    tail_lines: list[str] = []
    buffer = ""

    try:
        if proc.stdout is not None:
            while True:
                chunk = await proc.stdout.read(512)
                if not chunk:
                    break
                if cancel_event.is_set():
                    raise BrowserInstallCancelledError("已取消组件安装")

                text = chunk.decode("utf-8", errors="replace")
                buffer += text
                segments = re.split(r"[\r\n]+", buffer)
                buffer = segments[-1]
                for seg in segments[:-1]:
                    cleaned = seg.strip()
                    if not cleaned:
                        continue
                    tail_lines.append(cleaned)
                    if len(tail_lines) > 20:
                        tail_lines.pop(0)
                    pct = extract_progress_percent(cleaned)
                    if pct is not None:
                        capped = min(99.0, pct)
                        on_progress(
                            capped,
                            f"正在下载直播间读取组件（{capped:.0f}%）…",
                        )
                    elif "downloading" in cleaned.lower():
                        on_progress(0.0, "正在下载直播间读取组件…")

        if buffer.strip():
            cleaned = buffer.strip()
            tail_lines.append(cleaned)
            pct = extract_progress_percent(cleaned)
            if pct is not None:
                capped = min(99.0, pct)
                on_progress(capped, f"正在下载直播间读取组件（{capped:.0f}%）…")

        rc = await proc.wait()
        if cancel_event.is_set():
            raise BrowserInstallCancelledError("已取消组件安装")
        if rc != 0:
            detail = tail_lines[-1] if tail_lines else f"exit code {rc}"
            log.warning(
                "Playwright Chromium install failed via %s (rc=%s): %s",
                source_label,
                rc,
                detail,
            )
            raise RuntimeError("直播间读取组件安装失败，请检查网络后重试")
    except BaseException:
        await _reap_process(proc)
        raise
    finally:
        cancel_watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await cancel_watcher


async def _default_install_chromium(
    target_browsers_dir: Path,
    on_progress: ProgressCallback,
    cancel_event: asyncio.Event,
) -> None:
    """Invoke Playwright's bundled driver CLI to install Chromium into ``target_browsers_dir``.

    Tries China domestic npmmirror first (no VPN required) and falls back to the official CDN.
    Preserves system proxy environment variables so corporate/local proxies also work.
    """
    if cancel_event.is_set():
        raise BrowserInstallCancelledError("已取消组件安装")

    target_browsers_dir.mkdir(parents=True, exist_ok=True)
    cmd = resolve_playwright_driver_cmd()

    # Preserve system proxy settings (do NOT strip_proxy_env) for downloading Chromium.
    base_env = dict(os.environ)
    base_env["PLAYWRIGHT_BROWSERS_PATH"] = str(target_browsers_dir.expanduser().resolve())

    # If the user explicitly configured PLAYWRIGHT_DOWNLOAD_HOST, honor it directly.
    if base_env.get("PLAYWRIGHT_DOWNLOAD_HOST", "").strip():
        await _run_playwright_install_once(
            cmd,
            env=base_env,
            source_label="自定义源",
            on_progress=on_progress,
            cancel_event=cancel_event,
        )
        return

    attempts: list[tuple[str, str | None]] = [
        ("国内镜像", PLAYWRIGHT_CHINA_MIRROR_HOST),
        ("官方源", None),
    ]
    last_err: Exception | None = None
    for idx, (label, host_override) in enumerate(attempts):
        if cancel_event.is_set():
            raise BrowserInstallCancelledError("已取消内置 Chromium 安装")
        attempt_env = dict(base_env)
        if host_override is not None:
            attempt_env["PLAYWRIGHT_DOWNLOAD_HOST"] = host_override
        else:
            attempt_env.pop("PLAYWRIGHT_DOWNLOAD_HOST", None)
        try:
            await _run_playwright_install_once(
                cmd,
                env=attempt_env,
                source_label=label,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
            return
        except (asyncio.CancelledError, BrowserInstallCancelledError):
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            log.warning("Chromium install failed via %s: %s", label, exc)
            if idx + 1 < len(attempts):
                on_progress(0.0, "正在切换备用线路重试下载…")
    log.warning("All Chromium install attempts failed: %s", last_err)
    raise RuntimeError("直播间读取组件安装失败，请检查网络后重试")


class BrowserInstaller:
    """Manages one-click installation, progress reporting, and cancellation of bundled Chromium."""

    def __init__(
        self,
        *,
        events: EventBus | None = None,
        install_fn: BrowserInstallFn | None = None,
        detect_browser_fn: DetectBrowserFn | None = None,
    ) -> None:
        self._events = events
        self._install_fn: BrowserInstallFn = install_fn or _default_install_chromium
        self._detect_browser_fn: DetectBrowserFn = detect_browser_fn or detect_browser

        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._cancel_event = asyncio.Event()
        self._idle_event = asyncio.Event()
        self._idle_event.set()

        self._active_data_root: Path | None = None
        self._state_data_root: Path | None = None
        self._install_state: BrowserInstallState = "idle"
        self._percent: float = 0.0
        self._message: str = ""
        self._error: str | None = None

    def bind_events(self, events: EventBus) -> None:
        """Attach or replace the EventBus used to broadcast ``browser_install_updated`` frames."""
        self._events = events

    @property
    def is_installing(self) -> bool:
        return self._task is not None and not self._task.done()

    def _build_status(self, data_root: Path) -> BrowserInstallStatusModel:
        resolved = data_root.expanduser().resolve()

        if self.is_installing and self._active_data_root is not None:
            return BrowserInstallStatusModel(
                ready=False,
                browser_kind=None,
                browser_name="",
                browser_path=None,
                install_state="installing",
                percent=self._percent,
                message=self._message or "正在安装直播间读取组件…",
                error=None,
                estimated_size_mb=ESTIMATED_CHROMIUM_SIZE_MB,
            )

        detected = self._detect_browser_fn(resolved)
        if detected is not None:
            return BrowserInstallStatusModel(
                ready=True,
                browser_kind=detected.kind,
                browser_name=detected.display_name,
                browser_path=str(detected.path),
                install_state="ready",
                percent=100.0,
                message=f"{detected.display_name} 已就绪",
                error=None,
                estimated_size_mb=ESTIMATED_CHROMIUM_SIZE_MB,
            )

        if self._state_data_root == resolved and self._install_state in ("failed", "cancelled"):
            return BrowserInstallStatusModel(
                ready=False,
                browser_kind=None,
                browser_name="",
                browser_path=None,
                install_state=self._install_state,
                percent=self._percent,
                message=self._message,
                error=self._error,
                estimated_size_mb=ESTIMATED_CHROMIUM_SIZE_MB,
            )

        return BrowserInstallStatusModel(
            ready=False,
            browser_kind=None,
            browser_name="",
            browser_path=None,
            install_state="idle",
            percent=0.0,
            message="尚未检测到可用浏览器，可一键安装直播间读取组件",
            error=None,
            estimated_size_mb=ESTIMATED_CHROMIUM_SIZE_MB,
        )

    def _emit_status(self, data_root: Path) -> BrowserInstallStatusModel:
        status = self._build_status(data_root)
        if self._events is not None:
            self._events.publish("browser_install_updated", ws_console.frame_data(status))
        return status

    def get_status(self, data_root: Path) -> BrowserInstallStatusModel:
        """Inspect live browser readiness and active Chromium installation progress."""
        return self._build_status(data_root)

    async def start_install(self, data_root: Path) -> BrowserInstallStatusModel:
        """Start background installation of bundled Chromium, or return ``ready`` idempotently."""
        async with self._lock:
            resolved = data_root.expanduser().resolve()

            if self.is_installing:
                return self._build_status(self._active_data_root or resolved)

            detected = self._detect_browser_fn(resolved)
            if detected is not None:
                self._state_data_root = resolved
                self._install_state = "ready"
                self._percent = 100.0
                self._message = f"{detected.display_name} 已就绪"
                self._error = None
                return self._build_status(resolved)

            cancel_event = asyncio.Event()
            self._cancel_event = cancel_event
            self._active_data_root = resolved
            self._state_data_root = resolved
            self._install_state = "installing"
            self._percent = 0.0
            self._message = "正在准备安装直播间读取组件…"
            self._error = None
            self._idle_event.clear()

            loop = asyncio.get_running_loop()
            self._task = loop.create_task(
                self._run_install(resolved, cancel_event=cancel_event),
                name="browser-chromium-install",
            )
            return self._emit_status(resolved)

    async def _run_install(self, data_root: Path, *, cancel_event: asyncio.Event) -> None:
        current_task = asyncio.current_task()
        target_browsers_dir = browsers_dir(data_root)

        def _on_progress(percent: float, message: str) -> None:
            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                return
            clamped = max(self._percent, min(99.0, round(float(percent), 1)))
            changed = clamped != self._percent or (message and message != self._message)
            self._percent = clamped
            if message:
                self._message = message
            if changed:
                self._emit_status(data_root)

        try:
            await self._install_fn(target_browsers_dir, _on_progress, cancel_event)

            if cancel_event.is_set() or self._cancel_event is not cancel_event:
                raise BrowserInstallCancelledError("已取消组件安装")

            detected = self._detect_browser_fn(data_root)
            if detected is None:
                log.warning(
                    "Chromium install finished but binary was not detected in %s",
                    data_root,
                )
                raise RuntimeError("直播间读取组件安装未完成，请重试")

            self._percent = 100.0
            self._install_state = "ready"
            self._error = None
            self._message = f"{detected.display_name} 已就绪"
            if self._task is current_task:
                self._task = None
                self._active_data_root = None
            self._emit_status(data_root)
        except (asyncio.CancelledError, BrowserInstallCancelledError) as exc:
            is_current = self._cancel_event is cancel_event
            if self._task is current_task:
                self._task = None
                self._active_data_root = None
            if is_current:
                already_cancelled = self._install_state == "cancelled"
                self._install_state = "cancelled"
                self._message = "已取消组件安装"
                self._error = None
                if not already_cancelled:
                    self._emit_status(data_root)
            if isinstance(exc, asyncio.CancelledError):
                raise
        except Exception as exc:  # noqa: BLE001
            is_current = self._cancel_event is cancel_event
            if self._task is current_task:
                self._task = None
                self._active_data_root = None
            if is_current:
                if cancel_event.is_set():
                    already_cancelled = self._install_state == "cancelled"
                    self._install_state = "cancelled"
                    self._message = "已取消组件安装"
                    self._error = None
                    if not already_cancelled:
                        self._emit_status(data_root)
                else:
                    log.warning("Bundled Chromium installation failed: %s", exc)
                    self._install_state = "failed"
                    self._error = "直播间读取组件安装失败，请检查网络后重试"
                    self._message = self._error
                    self._emit_status(data_root)
        finally:
            if self._task is current_task:
                self._task = None
                self._active_data_root = None
            if not self.is_installing:
                self._idle_event.set()

    async def cancel_install(self, data_root: Path | None = None) -> BrowserInstallStatusModel:
        """Cancel any active Chromium installation and return updated status."""
        async with self._lock:
            target_root = (
                data_root.expanduser().resolve()
                if data_root is not None
                else (self._active_data_root or self._state_data_root or Path.cwd())
            )
            task = self._task
            if task is None or task.done():
                return self._build_status(target_root)

            active_root = self._active_data_root or target_root
            self._cancel_event.set()
            self._install_state = "cancelled"
            self._message = "已取消内置 Chromium 安装"
            self._error = None
            self._task = None
            self._active_data_root = None
            self._state_data_root = active_root
            task.cancel()

        with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
            await asyncio.wait_for(task, timeout=3.0)
        self._idle_event.set()
        return self._emit_status(active_root)

    async def wait_idle(self, timeout_sec: float | None = None) -> None:
        """Wait until any active installation task finishes or cancels."""
        if timeout_sec is not None:
            await asyncio.wait_for(self._idle_event.wait(), timeout=timeout_sec)
        else:
            await self._idle_event.wait()

    async def shutdown(self) -> None:
        """Cancel and drain any active installation during application shutdown."""
        task = self._task
        self._cancel_event.set()
        self._task = None
        self._active_data_root = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(task, timeout=3.0)
        self._idle_event.set()
