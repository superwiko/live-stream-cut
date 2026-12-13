"""Cross-platform path management and Chrome / FFmpeg / ffprobe executable probing."""

from __future__ import annotations

import os
import platform
import shutil
from collections.abc import Callable
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
RESOURCES_DIR = BACKEND_ROOT / "resources"
DEFAULT_SELECTORS_RESOURCE = RESOURCES_DIR / "douyin_selectors.default.json"


def data_dir(override: Path | None = None) -> Path:
    """Return the local data directory (default: ~/.live-stream-cut)."""
    if override is not None:
        return override.expanduser().resolve()
    env_dir = os.environ.get("LIVE_CUT_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".live-stream-cut").resolve()


def db_path(root: Path | None = None) -> Path:
    return data_dir(root) / "app.sqlite3"


def profiles_dir(root: Path | None = None) -> Path:
    return data_dir(root) / "profiles"


def scout_profile_dir(root: Path | None = None) -> Path:
    return profiles_dir(root) / "scout"


def config_dir(root: Path | None = None) -> Path:
    return data_dir(root) / "config"


def logs_dir(root: Path | None = None) -> Path:
    return data_dir(root) / "logs"


def recordings_dir(root: Path | None = None) -> Path:
    return data_dir(root) / "recordings"


def selectors_path(root: Path | None = None) -> Path:
    return config_dir(root) / "douyin_selectors.json"


def ensure_data_dirs(root: Path | None = None) -> Path:
    """Create the data directory tree and copy default selectors if missing."""
    base = data_dir(root)
    for directory in (
        base,
        profiles_dir(base),
        scout_profile_dir(base),
        config_dir(base),
        logs_dir(base),
        recordings_dir(base),
    ):
        directory.mkdir(parents=True, exist_ok=True)

    target_selectors = selectors_path(base)
    if not target_selectors.exists() and DEFAULT_SELECTORS_RESOURCE.exists():
        shutil.copy2(DEFAULT_SELECTORS_RESOURCE, target_selectors)

    return base


def _chrome_candidates(system_name: str) -> list[Path]:
    if system_name == "Darwin":
        return [
            Path("/", "Applications", "Google Chrome.app", "Contents", "MacOS", "Google Chrome"),
            Path.home()
            / "Applications"
            / "Google Chrome.app"
            / "Contents"
            / "MacOS"
            / "Google Chrome",
        ]
    if system_name == "Windows":
        roots = [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ]
        return [Path(r) / "Google" / "Chrome" / "Application" / "chrome.exe" for r in roots if r]
    return [
        Path("/", "usr", "bin", "google-chrome"),
        Path("/", "usr", "bin", "google-chrome-stable"),
        Path("/", "usr", "bin", "chromium"),
    ]


def detect_chrome(
    *,
    system_name: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> Path | None:
    """Locate the installed system Google Chrome binary across macOS / Windows / Linux."""
    env_override = os.environ.get("LIVE_CUT_CHROME_PATH")
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file():
            return candidate

    sys_name = system_name or platform.system()
    for candidate in _chrome_candidates(sys_name):
        if candidate.is_file():
            return candidate

    for binary in ("google-chrome", "google-chrome-stable", "chrome", "chromium"):
        found = which(binary)
        if found:
            return Path(found)
    return None


def _media_tool_candidates(tool_name: str, system_name: str) -> list[Path]:
    if system_name == "Darwin":
        return [
            Path("/", "opt", "homebrew", "bin", tool_name),
            Path("/", "usr", "local", "bin", tool_name),
        ]
    if system_name == "Windows":
        exe = f"{tool_name}.exe"
        roots = [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("LOCALAPPDATA"),
        ]
        return [Path(r) / "ffmpeg" / "bin" / exe for r in roots if r]
    return [
        Path("/", "usr", "bin", tool_name),
        Path("/", "usr", "local", "bin", tool_name),
    ]


def detect_ffmpeg(
    *,
    system_name: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> Path | None:
    """Locate the system FFmpeg executable via override, PATH, and standard paths."""
    env_override = os.environ.get("LIVE_CUT_FFMPEG_PATH")
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file():
            return candidate

    found = which("ffmpeg")
    if found:
        return Path(found)

    sys_name = system_name or platform.system()
    for candidate in _media_tool_candidates("ffmpeg", sys_name):
        if candidate.is_file():
            return candidate

    return None


def detect_ffprobe(
    *,
    system_name: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> Path | None:
    """Locate the system ffprobe executable via override, sibling of ffmpeg, PATH, and std paths."""
    env_override = os.environ.get("LIVE_CUT_FFPROBE_PATH")
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file():
            return candidate

    found = which("ffprobe")
    if found:
        return Path(found)

    ffmpeg_bin = detect_ffmpeg(system_name=system_name, which=which)
    if ffmpeg_bin is not None:
        exe_name = "ffprobe.exe" if ffmpeg_bin.suffix.lower() == ".exe" else "ffprobe"
        sibling = ffmpeg_bin.parent / exe_name
        if sibling.is_file():
            return sibling

    sys_name = system_name or platform.system()
    for candidate in _media_tool_candidates("ffprobe", sys_name):
        if candidate.is_file():
            return candidate

    return None


def disk_free_gb(path: Path | str) -> float:
    """Return free disk space in GiB for ``path`` (climbing to nearest existing parent)."""
    target = Path(path).expanduser()
    probe = target
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return 0.0
    return round(usage.free / (1024**3), 2)
