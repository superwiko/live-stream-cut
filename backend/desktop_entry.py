"""macOS desktop application launcher for LiveCut.app (PyInstaller entry point)."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger("desktop_entry")

BUNDLED_APP_VERSION = "0.2.1"

# Prevent huggingface_hub Xet protocol from bypassing domestic mirrors (hf-mirror.com).
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
# Default GitHub Releases repository for out-of-the-box in-app update checks.
os.environ.setdefault("LIVE_CUT_UPDATE_REPO", "superwiko/live-stream-cut")

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ui_proc_lock = threading.Lock()
_ui_window_proc: subprocess.Popen[bytes] | None = None
_reopen_callback: Any = None
_nsapp_patched = False


def ui_window_profile_dir(data_root: Path) -> Path:
    """Return the dedicated browser profile directory used by LiveCut's standalone UI window."""
    return (data_root / "profiles" / "ui-window").expanduser().resolve()


def _get_ui_window_proc() -> subprocess.Popen[bytes] | None:
    with _ui_proc_lock:
        return _ui_window_proc


def _set_ui_window_proc(proc: subprocess.Popen[bytes] | None) -> None:
    global _ui_window_proc
    with _ui_proc_lock:
        _ui_window_proc = proc


def _bundle_search_roots() -> list[Path]:
    """Return candidate directories where PyInstaller places bundled resources."""
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(str(meipass)).resolve())

    if getattr(sys, "frozen", False):
        exe_parent = Path(sys.executable).resolve().parent
        roots.append(exe_parent)
        roots.append((exe_parent / "_internal").resolve())
        roots.append(exe_parent.parent.resolve())
        roots.append((exe_parent.parent / "Resources").resolve())
        roots.append((exe_parent.parent / "Frameworks").resolve())
    else:
        backend_dir = Path(__file__).resolve().parent
        roots.append(backend_dir)
        roots.append(backend_dir.parent)

    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def configure_runtime_env() -> None:
    """Auto-configure runtime environment variables for packaged and local execution.

    Respects explicit caller overrides for ``LIVE_CUT_HOST``, ``LIVE_CUT_PORT``,
    ``LIVE_CUT_DATA_DIR``, ``LIVE_CUT_NO_GUI``, ``LIVE_CUT_MODE``,
    ``LIVE_CUT_FRONTEND_DIST``, and ``LIVE_CUT_BUNDLED_BIN_DIR``.
    """
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    os.environ.setdefault("LIVE_CUT_MODE", "real")
    os.environ.setdefault("LIVE_CUT_HOST", "127.0.0.1")
    os.environ.setdefault("LIVE_CUT_PORT", "8790")

    roots = _bundle_search_roots()

    existing_frontend = os.environ.get("LIVE_CUT_FRONTEND_DIST", "").strip()
    if not existing_frontend or not (Path(existing_frontend).expanduser() / "index.html").is_file():
        os.environ.pop("LIVE_CUT_FRONTEND_DIST", None)
        for root in roots:
            for rel in ("frontend_dist", "frontend/dist"):
                candidate = root / rel
                if (candidate / "index.html").is_file():
                    os.environ["LIVE_CUT_FRONTEND_DIST"] = str(candidate.resolve())
                    break
            if os.environ.get("LIVE_CUT_FRONTEND_DIST"):
                break

    existing_bin = os.environ.get("LIVE_CUT_BUNDLED_BIN_DIR", "").strip()
    if not existing_bin or not (Path(existing_bin).expanduser() / "ffmpeg").is_file():
        os.environ.pop("LIVE_CUT_BUNDLED_BIN_DIR", None)
        for root in roots:
            candidate = root / "bin"
            if (candidate / "ffmpeg").is_file():
                os.environ["LIVE_CUT_BUNDLED_BIN_DIR"] = str(candidate.resolve())
                break


def _probe_host(host: str) -> str:
    cleaned = host.strip()
    if cleaned in ("", "0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    return cleaned


def check_health(base_url: str, *, timeout_sec: float = 0.8) -> bool:
    """Return True if ``<base_url>/api/health`` responds HTTP 200 with ``status == 'ok'``."""
    url = f"{base_url.rstrip('/')}/api/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout_sec) as resp:
            if resp.status != 200:
                return False
            body = resp.read().decode("utf-8", errors="replace")
            data = json.loads(body)
            return isinstance(data, dict) and data.get("status") == "ok"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def wait_for_health(
    base_url: str,
    *,
    server_thread: threading.Thread,
    timeout_sec: float = 30.0,
    interval_sec: float = 0.2,
) -> bool:
    """Poll ``/api/health`` until healthy, server thread exits, or timeout expires."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if check_health(base_url, timeout_sec=0.8):
            return True
        if not server_thread.is_alive():
            return False
        time.sleep(interval_sec)
    return check_health(base_url, timeout_sec=0.8)


def detect_desktop_app_browser(
    *,
    data_root: Path | None = None,
    system_name: str | None = None,
) -> Path | None:
    """Locate local Chrome, Edge, or bundled Chromium for ``--app`` standalone window mode."""
    sys_name = system_name or platform.system()
    candidates: list[Path] = []

    env_chrome = os.environ.get("LIVE_CUT_CHROME_PATH", "").strip()
    if env_chrome:
        candidates.append(Path(env_chrome).expanduser())

    if sys_name == "Darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path.home() / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ]
        )
    elif sys_name == "Windows":
        for root in (
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ):
            if root:
                candidates.append(Path(root) / "Google/Chrome/Application/chrome.exe")
                candidates.append(Path(root) / "Microsoft/Edge/Application/msedge.exe")
    else:
        for name in (
            "google-chrome",
            "google-chrome-stable",
            "microsoft-edge",
            "microsoft-edge-stable",
        ):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()

    if data_root is not None:
        try:
            from app.services.media.browser_installer import detect_available_browser

            detected = detect_available_browser(data_root, system_name=sys_name)
            if detected is not None and detected.path.is_file():
                return detected.path.resolve()
        except Exception as exc:  # noqa: BLE001
            log.debug("Bundled Chromium fallback probe failed: %s", exc)

    return None


def _activate_ui_window_app(profile_dir: Path) -> None:
    """Bring LiveCut's dedicated Chrome/Edge ``--app`` process to the foreground on macOS."""
    if platform.system() != "Darwin":
        return
    resolved_dir = profile_dir.expanduser().resolve()
    if resolved_dir.name != "ui-window" or resolved_dir.parent.name != "profiles":
        return
    flag_text = f"--user-data-dir={resolved_dir}"
    pattern = re.escape(flag_text)
    try:
        res = subprocess.run(
            ["pgrep", "-fl", pattern],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return
    if res.returncode != 0 or not res.stdout.strip():
        return

    try:
        from AppKit import NSRunningApplication  # type: ignore[import-untyped]
    except Exception:  # noqa: BLE001
        return

    for line in res.stdout.splitlines():
        pid_str, _, cmdline = line.strip().partition(" ")
        if not pid_str.isdigit() or "--type=" in cmdline:
            continue
        pid = int(pid_str)
        running_app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if running_app is not None:
            # NSApplicationActivateIgnoringOtherApps = 1 << 1 = 2
            with contextlib.suppress(Exception):
                running_app.activateWithOptions_(2)
            return


def _install_macos_reopen_hook(on_reopen: Any) -> bool:
    """Patch ``rumps`` NSApplication delegate so clicking the Dock icon reopens the UI window."""
    global _reopen_callback, _nsapp_patched
    _reopen_callback = on_reopen
    if _nsapp_patched:
        return True
    try:
        import rumps.rumps as rumps_mod  # type: ignore[import-untyped]

        base_cls = rumps_mod.NSApp

        class LiveCutNSApp(base_cls):  # type: ignore[valid-type,misc]
            def applicationShouldHandleReopen_hasVisibleWindows_(  # noqa: N802
                self: Any,
                _sender: Any,
                _has_visible_windows: bool,
            ) -> bool:
                cb = _reopen_callback
                if callable(cb):
                    try:
                        cb()
                    except Exception:  # noqa: BLE001
                        log.exception("Dock reopen callback failed")
                return True

        rumps_mod.NSApp = LiveCutNSApp
        _nsapp_patched = True
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to install macOS Dock reopen hook: %s", exc)
        return False


def open_app_window(url: str, data_root: Path) -> bool:
    """Open LiveCut UI in a standalone ``--app`` window, falling back to ``open``."""
    browser = detect_desktop_app_browser(data_root=data_root)
    if browser is not None:
        profile_dir = ui_window_profile_dir(data_root)
        profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.Popen(
                [
                    str(browser),
                    f"--app={url}",
                    f"--user-data-dir={profile_dir}",
                    "--new-window",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            _set_ui_window_proc(proc)
            # Ensure Chrome/Edge comes to front even when triggered from a Dock icon click
            # where LiveCut's AppKit process briefly became frontmost.
            threading.Timer(0.25, _activate_ui_window_app, args=(profile_dir,)).start()
            return True
        except OSError as exc:
            log.warning("Failed to launch app window via %s: %s", browser, exc)

    try:
        if platform.system() == "Darwin":
            subprocess.Popen(
                ["open", url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        import webbrowser

        return bool(webbrowser.open(url))
    except OSError as exc:
        log.warning("Failed to open default browser for %s: %s", url, exc)
        return False


def _close_ui_windows(ui_profile_dir: Path, ui_proc: subprocess.Popen[bytes] | None) -> None:
    """Gracefully close only LiveCut's dedicated ``--app`` Chrome/Edge UI window(s)."""
    if ui_proc is not None and ui_proc.poll() is None:
        with contextlib.suppress(OSError):
            ui_proc.terminate()
        try:
            ui_proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                ui_proc.kill()
        except OSError:
            pass

    resolved_dir = ui_profile_dir.expanduser().resolve()
    # Guard against ever matching a user's regular Chrome/Edge profile directory.
    if resolved_dir.name != "ui-window" or resolved_dir.parent.name != "profiles":
        return

    flag_text = f"--user-data-dir={resolved_dir}"
    pattern = re.escape(flag_text)
    exact_flag_re = re.compile(rf"(?:^|\s){pattern}(?:\s|$)")

    try:
        res = subprocess.run(
            ["pgrep", "-fl", pattern],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return

    if res.returncode != 0 or not res.stdout.strip():
        return

    self_pid = os.getpid()
    parent_pid = os.getppid()
    for line in res.stdout.splitlines():
        pid_str, _, cmdline = line.strip().partition(" ")
        if not pid_str.isdigit():
            continue
        pid = int(pid_str)
        if pid <= 0 or pid in (self_pid, parent_pid):
            continue
        if not exact_flag_re.search(cmdline):
            continue
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, signal.SIGTERM)


def resolve_current_recordings_dir(base_url: str, data_root: Path) -> Path:
    """Fetch active ``recordings_dir`` from local API settings, falling back to default path."""
    from app.core.paths import recordings_dir as default_recordings_dir

    fallback = default_recordings_dir(data_root)
    url = f"{base_url.rstrip('/')}/api/settings"
    req = urllib.request.Request(url, method="GET")
    try:
        with _LOCAL_OPENER.open(req, timeout=1.5) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(payload, dict):
                    raw = str(payload.get("recordings_dir") or "").strip()
                    if raw:
                        return Path(raw).expanduser().resolve()
                    default_raw = str(payload.get("default_recordings_dir") or "").strip()
                    if default_raw:
                        return Path(default_raw).expanduser().resolve()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass
    return fallback


def open_directory_in_finder(target: Path) -> None:
    """Create ``target`` if needed and reveal it in macOS Finder."""
    resolved = target.expanduser().resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        subprocess.Popen(
            ["open", str(resolved)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def _setup_entry_logging(data_root: Path) -> None:
    """Ensure launcher errors are captured in ``<data_root>/logs/desktop_entry.log``."""
    from app.core.paths import logs_dir

    l_dir = logs_dir(data_root)
    l_dir.mkdir(parents=True, exist_ok=True)
    log_file = l_dir / "desktop_entry.log"

    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            handlers=[logging.FileHandler(log_file, encoding="utf-8")],
        )
    else:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        log.addHandler(fh)


def _stop_uvicorn(server: Any, thread: threading.Thread, *, timeout_sec: float = 15.0) -> None:
    server.should_exit = True
    thread.join(timeout=timeout_sec)


def _resolve_host_pid() -> int | None:
    """Return valid outer host app PID from ``LIVE_CUT_HOST_PID`` (> 1 and != self), or None."""
    raw = os.environ.get("LIVE_CUT_HOST_PID", "").strip()
    if raw and raw.isascii() and raw.isdigit():
        pid = int(raw)
        if pid > 1 and pid != os.getpid():
            return pid
    return None


def _run_headless(
    server: Any,
    thread: threading.Thread,
    *,
    fastapi_app: Any | None = None,
    data_root: Path | None = None,
) -> int:
    """Run without macOS menu bar or browser launch, exiting cleanly on SIGTERM/SIGINT."""
    stop_event = threading.Event()

    def _request_quit() -> None:
        log.info("Headless shutdown requested; stopping uvicorn")
        stop_event.set()
        server.should_exit = True
        host_pid = _resolve_host_pid()
        if host_pid is not None:
            log.info("Signaling outer host app PID %d with SIGTERM", host_pid)
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(host_pid, signal.SIGTERM)

    def _on_signal(signum: int, _frame: Any) -> None:
        log.info("Received signal %d in headless mode; initiating graceful shutdown", signum)
        stop_event.set()
        server.should_exit = True

    if fastapi_app is not None:
        fastapi_app.state.request_app_quit = _request_quit

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    while thread.is_alive() and not stop_event.is_set():
        stop_event.wait(timeout=0.25)

    if data_root is not None:
        _close_ui_windows(ui_window_profile_dir(data_root), _get_ui_window_proc())
    _stop_uvicorn(server, thread)
    return 0


def _format_menubar_duration(elapsed_ms: int) -> str:
    """Format recording elapsed milliseconds as ``HH:MM:SS`` for the macOS menu bar."""
    total_sec = max(0, int(elapsed_ms) // 1000)
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _read_recording_status(fastapi_app: Any | None) -> tuple[bool, str, int, str]:
    """Safely read ``(is_recording, record_state, elapsed_ms, room_name)`` from runtime."""
    if fastapi_app is None:
        return (False, "stopped", 0, "")
    try:
        runtime = getattr(fastapi_app.state, "runtime", None)
        if runtime is None:
            return (False, "stopped", 0, "")
        record_state = str(getattr(runtime, "record_state", "stopped") or "stopped")
        is_recording = record_state == "recording"
        elapsed_ms = 0
        room_name = ""
        snap_fn = getattr(runtime, "snapshot", None)
        if callable(snap_fn):
            snap = snap_fn()
            elapsed_ms = int(getattr(snap, "elapsed_ms", 0) or 0)
            room_name = str(
                getattr(snap, "room_title", "") or getattr(snap, "room_id", "") or ""
            ).strip()
        else:
            elapsed_ms = int(getattr(runtime, "_elapsed_ms", 0) or 0)
            room_name = str(
                getattr(runtime, "_room_title", "") or getattr(runtime, "_room_id", "") or ""
            ).strip()
        return (is_recording, record_state, elapsed_ms, room_name)
    except Exception:  # noqa: BLE001
        return (False, "stopped", 0, "")


def _sync_menubar_status(app: Any, status_item: Any, fastapi_app: Any | None) -> None:
    """Update menu bar title and top status item to reflect current recording state."""
    is_recording, _record_state, elapsed_ms, room_name = _read_recording_status(fastapi_app)
    if is_recording:
        new_title = f"LiveCut ● {_format_menubar_duration(elapsed_ms)}"
        room_label = room_name or "直播间"
        new_status = f"● 正在录制：{room_label}"
    else:
        new_title = "LiveCut"
        new_status = "空闲 · 未在录制"

    with contextlib.suppress(Exception):
        if app.title != new_title:
            app.title = new_title
    with contextlib.suppress(Exception):
        if status_item.title != new_status:
            status_item.title = new_status


def _confirm_quit_if_recording(fastapi_app: Any | None, alert_fn: Any) -> bool:
    """Prompt the user before quitting if a recording is currently active."""
    _is_recording, record_state, _elapsed_ms, room_name = _read_recording_status(fastapi_app)
    if record_state not in ("recording", "stopping"):
        return True
    room_label = room_name or "当前直播间"
    res = alert_fn(
        title="正在录制中",
        message=f"LiveCut 正在录制「{room_label}」，退出会停止本场录制。确定要退出吗？",
        ok="停止录制并退出",
        cancel="继续录制",
    )
    return bool(res == 1)


def _run_menubar(
    *,
    server: Any,
    thread: threading.Thread,
    base_url: str,
    data_root: Path,
    fastapi_app: Any | None = None,
) -> int:
    """Attach macOS menu bar icon via ``rumps`` and open the desktop UI window."""
    import rumps

    from app.core.paths import logs_dir

    profile_dir = ui_window_profile_dir(data_root)
    shutting_down = threading.Event()
    quit_requested = threading.Event()

    def _cleanup_resources() -> None:
        if shutting_down.is_set():
            return
        shutting_down.set()
        log.info("Shutting down LiveCut desktop server...")
        _close_ui_windows(profile_dir, _get_ui_window_proc())
        _stop_uvicorn(server, thread)

    def _graceful_quit(_sender: Any = None, *, confirm_recording: bool = False) -> None:
        if confirm_recording and not _confirm_quit_if_recording(fastapi_app, rumps.alert):
            return
        _cleanup_resources()
        with contextlib.suppress(Exception):
            rumps.quit_application()

    def _on_user_quit(_sender: Any = None) -> None:
        _graceful_quit(_sender, confirm_recording=True)

    def _request_quit() -> None:
        log.info("LiveCut quit requested via backend hook (e.g. self-updater)")
        quit_requested.set()
        server.should_exit = True

    def _on_signal(signum: int, _frame: Any) -> None:
        log.info("Received signal %d; shutting down LiveCut", signum)
        quit_requested.set()
        server.should_exit = True

    def _reopen_workspace() -> None:
        log.info("Dock reopen triggered; opening LiveCut workspace window")
        open_app_window(base_url, data_root)

    if fastapi_app is not None:
        fastapi_app.state.request_app_quit = _request_quit
        fastapi_app.state.close_ui_window = lambda: _close_ui_windows(
            profile_dir, _get_ui_window_proc()
        )

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    # Patch rumps NSApp delegate BEFORE creating rumps.App so clicking the Dock icon
    # reopens/focuses the workspace window and Dock Quit / Cmd+Q cleans up cleanly.
    _install_macos_reopen_hook(_reopen_workspace)
    with contextlib.suppress(Exception):
        rumps.events.before_quit.register(_cleanup_resources)

    app = rumps.App("LiveCut", quit_button=None)

    def _poll_quit(timer: Any) -> None:
        if quit_requested.is_set() or not thread.is_alive():
            with contextlib.suppress(Exception):
                timer.stop()
            _graceful_quit(confirm_recording=False)

    quit_timer = rumps.Timer(_poll_quit, 0.2)
    quit_timer.start()

    def _open_workspace(_sender: Any = None) -> None:
        open_app_window(base_url, data_root)

    def _open_recordings(_sender: Any = None) -> None:
        open_directory_in_finder(resolve_current_recordings_dir(base_url, data_root))

    def _open_logs(_sender: Any = None) -> None:
        open_directory_in_finder(logs_dir(data_root))

    status_item = rumps.MenuItem("空闲 · 未在录制", callback=None)
    app.menu = [
        status_item,
        None,
        rumps.MenuItem("显示 LiveCut 窗口", callback=_open_workspace),
        rumps.MenuItem("打开录像文件夹", callback=_open_recordings),
        None,
        (
            "帮助",
            [
                rumps.MenuItem("打开日志文件夹", callback=_open_logs),
            ],
        ),
        None,
        rumps.MenuItem("退出 LiveCut", callback=_on_user_quit),
    ]

    def _poll_status(_timer: Any) -> None:
        _sync_menubar_status(app, status_item, fastapi_app)

    status_timer = rumps.Timer(_poll_status, 1.0)
    status_timer.start()

    open_app_window(base_url, data_root)
    try:
        app.run()
    finally:
        with contextlib.suppress(Exception):
            status_timer.stop()
        with contextlib.suppress(Exception):
            quit_timer.stop()
        _close_ui_windows(profile_dir, _get_ui_window_proc())
        _stop_uvicorn(server, thread)
    return 0


def _resolve_data_root_stdlib() -> Path:
    """Resolve LiveCut data root using stdlib only (safe before importing ``app.*``)."""
    env_dir = os.environ.get("LIVE_CUT_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".live-stream-cut").resolve()


def main() -> int:
    from overlay_bootstrap import bootstrap_overlay, mark_overlay_healthy

    raw_data_root = _resolve_data_root_stdlib()
    active_overlay = bootstrap_overlay(raw_data_root, bundled_version=BUNDLED_APP_VERSION)

    configure_runtime_env()

    import uvicorn

    from app.config import load_config
    from app.core.paths import ensure_data_dirs
    from app.main import create_app

    cfg = load_config()
    ensure_data_dirs(cfg.data_root)
    _setup_entry_logging(cfg.data_root)
    if active_overlay is not None:
        log.info(
            "Activated hot-patch overlay v%s from %s",
            cfg.app_version,
            active_overlay,
        )

    no_gui = os.environ.get("LIVE_CUT_NO_GUI", "").strip().lower() in ("1", "true", "yes")
    ui_host = _probe_host(cfg.host)
    base_url = f"http://{ui_host}:{cfg.port}"

    # Single-instance guard: reuse running LiveCut server if already listening on this port
    if check_health(base_url, timeout_sec=0.8):
        log.info("Existing LiveCut instance detected at %s", base_url)
        if not no_gui:
            open_app_window(base_url, cfg.data_root)
        return 0

    fastapi_app = create_app(config=cfg)
    uv_config = uvicorn.Config(
        fastapi_app,
        host=cfg.host,
        port=cfg.port,
        log_level="info",
        log_config=None,
        timeout_graceful_shutdown=3,
        access_log=False,
    )
    server = uvicorn.Server(uv_config)

    server_exc: list[BaseException] = []

    def _serve() -> None:
        try:
            server.run()
        except BaseException as exc:  # noqa: BLE001
            server_exc.append(exc)
            log.exception("Uvicorn server terminated with error: %s", exc)

    thread = threading.Thread(target=_serve, name="livecut-uvicorn", daemon=False)
    thread.start()

    if not wait_for_health(base_url, server_thread=thread, timeout_sec=30.0):
        log.error("LiveCut backend failed to become healthy at %s", base_url)
        _stop_uvicorn(server, thread, timeout_sec=5.0)
        if server_exc:
            raise server_exc[0]
        return 1

    mark_overlay_healthy(cfg.data_root)
    log.info("LiveCut backend ready at %s (no_gui=%s)", base_url, no_gui)
    if no_gui:
        return _run_headless(server, thread, fastapi_app=fastapi_app, data_root=cfg.data_root)
    return _run_menubar(
        server=server,
        thread=thread,
        base_url=base_url,
        data_root=cfg.data_root,
        fastapi_app=fastapi_app,
    )


if __name__ == "__main__":
    sys.exit(main())
