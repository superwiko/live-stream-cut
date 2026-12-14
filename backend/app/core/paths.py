"""Cross-platform path management and Browser / FFmpeg / ffprobe executable probing."""

from __future__ import annotations

import os
import platform
import re
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

BACKEND_ROOT = Path(__file__).resolve().parents[2]
RESOURCES_DIR = BACKEND_ROOT / "resources"
DEFAULT_SELECTORS_RESOURCE = RESOURCES_DIR / "douyin_selectors.default.json"

BrowserKind = Literal["chrome", "msedge", "chromium"]

_CHROMIUM_REV_RE = re.compile(r"chromium-(\d+)$", re.IGNORECASE)


@dataclass(frozen=True)
class DetectedBrowser:
    """Detected browser binary for anonymous Douyin stream discovery."""

    kind: BrowserKind
    path: Path
    channel: str | None
    display_name: str


def backend_root() -> Path:
    """Return backend root directory (supports PyInstaller frozen ``sys._MEIPASS`` bundles)."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidate = Path(str(meipass)).resolve()
            if candidate.is_dir():
                return candidate
        resources_root = (Path(sys.executable).resolve().parent.parent / "Resources").resolve()
        if resources_root.is_dir():
            return resources_root
    return BACKEND_ROOT


def resources_dir() -> Path:
    """Return bundled static resources directory (supports PyInstaller frozen bundles)."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            meipass_res = (Path(str(meipass)) / "resources").resolve()
            if meipass_res.is_dir():
                return meipass_res
        app_res = (
            Path(sys.executable).resolve().parent.parent / "Resources" / "resources"
        ).resolve()
        if app_res.is_dir():
            return app_res
        return backend_root() / "resources"
    return RESOURCES_DIR


def default_selectors_resource() -> Path:
    """Return path to ``douyin_selectors.default.json`` (supports PyInstaller frozen bundles)."""
    if getattr(sys, "frozen", False):
        candidate = resources_dir() / "douyin_selectors.default.json"
        if candidate.is_file():
            return candidate
    return DEFAULT_SELECTORS_RESOURCE


def bundled_bin_dir() -> Path | None:
    """Return bundled FFmpeg/ffprobe directory when packaged or overridden via env."""
    env_dir = os.environ.get("LIVE_CUT_BUNDLED_BIN_DIR", "").strip()
    if env_dir:
        candidate = Path(env_dir).expanduser().resolve()
        if candidate.is_dir():
            return candidate

    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            meipass_bin = (Path(str(meipass)) / "bin").resolve()
            if meipass_bin.is_dir():
                return meipass_bin
        resources_bin = (
            Path(sys.executable).resolve().parent.parent / "Resources" / "bin"
        ).resolve()
        if resources_bin.is_dir():
            return resources_bin

    return None


def bundled_frontend_dist_dir() -> Path | None:
    """Return built frontend dist directory when it exists and contains ``index.html``."""
    env_dir = os.environ.get("LIVE_CUT_FRONTEND_DIST", "").strip()
    if env_dir:
        candidate = Path(env_dir).expanduser().resolve()
        if (candidate / "index.html").is_file():
            return candidate

    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            meipass_dist = (Path(str(meipass)) / "frontend_dist").resolve()
            if (meipass_dist / "index.html").is_file():
                return meipass_dist
        resources_dist = (
            Path(sys.executable).resolve().parent.parent / "Resources" / "frontend_dist"
        ).resolve()
        if (resources_dist / "index.html").is_file():
            return resources_dist

    return None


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


def browsers_dir(root: Path | None = None) -> Path:
    return data_dir(root) / "browsers"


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
        browsers_dir(base),
        config_dir(base),
        logs_dir(base),
        recordings_dir(base),
    ):
        directory.mkdir(parents=True, exist_ok=True)

    target_selectors = selectors_path(base)
    source_selectors = default_selectors_resource()
    if not target_selectors.exists() and source_selectors.exists():
        shutil.copy2(source_selectors, target_selectors)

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


def _edge_candidates(system_name: str) -> list[Path]:
    if system_name == "Darwin":
        return [
            Path("/", "Applications", "Microsoft Edge.app", "Contents", "MacOS", "Microsoft Edge"),
            Path.home()
            / "Applications"
            / "Microsoft Edge.app"
            / "Contents"
            / "MacOS"
            / "Microsoft Edge",
        ]
    if system_name == "Windows":
        roots = [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ]
        return [Path(r) / "Microsoft" / "Edge" / "Application" / "msedge.exe" for r in roots if r]
    return [
        Path("/", "usr", "bin", "microsoft-edge"),
        Path("/", "usr", "bin", "microsoft-edge-stable"),
        Path("/", "usr", "bin", "msedge"),
    ]


def _chromium_revision_key(path: Path) -> tuple[int, str]:
    match = _CHROMIUM_REV_RE.search(path.name)
    rev = int(match.group(1)) if match else -1
    return (rev, path.name)


def detect_bundled_chromium(root: Path | None = None) -> Path | None:
    """Locate Playwright-downloaded Chromium binary under ``<data_root>/browsers/chromium-*``."""
    b_dir = browsers_dir(root)
    if not b_dir.is_dir():
        return None

    chromium_dirs = sorted(
        (d for d in b_dir.glob("chromium-*") if d.is_dir()),
        key=_chromium_revision_key,
        reverse=True,
    )
    relative_patterns: tuple[str, ...] = (
        "chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
        "chrome-linux*/chrome",
        "chrome-win*/chrome.exe",
    )
    for rev_dir in chromium_dirs:
        for pattern in relative_patterns:
            for candidate in sorted(rev_dir.glob(pattern)):
                if candidate.is_file():
                    return candidate.resolve()
    return None


def detect_browser(
    root: Path | None = None,
    *,
    system_name: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    chrome_candidates: Sequence[Path] | None = None,
    edge_candidates: Sequence[Path] | None = None,
) -> DetectedBrowser | None:
    """Three-tier browser detection: Chrome > Microsoft Edge > Bundled Playwright Chromium."""
    # Tier 1: System Google Chrome (or explicit LIVE_CUT_CHROME_PATH override)
    env_override = os.environ.get("LIVE_CUT_CHROME_PATH", "").strip()
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file():
            return DetectedBrowser(
                kind="chrome",
                path=candidate.resolve(),
                channel="chrome",
                display_name="Google Chrome",
            )

    sys_name = system_name or platform.system()
    tier1_paths = (
        list(chrome_candidates)
        if chrome_candidates is not None
        else [p for p in _chrome_candidates(sys_name) if p.name != "chromium"]
    )
    for candidate in tier1_paths:
        if candidate.is_file():
            return DetectedBrowser(
                kind="chrome",
                path=candidate.resolve(),
                channel="chrome",
                display_name="Google Chrome",
            )
    for binary in ("google-chrome", "google-chrome-stable", "chrome"):
        found = which(binary)
        if found:
            return DetectedBrowser(
                kind="chrome",
                path=Path(found).resolve(),
                channel="chrome",
                display_name="Google Chrome",
            )

    # Tier 2: System Microsoft Edge
    tier2_paths = (
        list(edge_candidates) if edge_candidates is not None else _edge_candidates(sys_name)
    )
    for candidate in tier2_paths:
        if candidate.is_file():
            return DetectedBrowser(
                kind="msedge",
                path=candidate.resolve(),
                channel="msedge",
                display_name="Microsoft Edge",
            )
    for binary in ("microsoft-edge", "microsoft-edge-stable", "msedge"):
        found = which(binary)
        if found:
            return DetectedBrowser(
                kind="msedge",
                path=Path(found).resolve(),
                channel="msedge",
                display_name="Microsoft Edge",
            )

    # Tier 3: Bundled Playwright Chromium under <data_root>/browsers/
    bundled_chromium = detect_bundled_chromium(root)
    if bundled_chromium is not None:
        return DetectedBrowser(
            kind="chromium",
            path=bundled_chromium,
            channel=None,
            display_name="内置 Chromium",
        )

    return None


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


def _bundled_media_tool(tool_name: str, system_name: str) -> Path | None:
    b_dir = bundled_bin_dir()
    if b_dir is None:
        return None
    names = (f"{tool_name}.exe", tool_name) if system_name == "Windows" else (tool_name,)
    for name in names:
        candidate = b_dir / name
        if candidate.is_file():
            return candidate.resolve()
    return None


def detect_ffmpeg(
    *,
    system_name: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> Path | None:
    """Locate FFmpeg via env override, bundled bin dir, PATH, and standard paths."""
    env_override = os.environ.get("LIVE_CUT_FFMPEG_PATH")
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file():
            return candidate

    sys_name = system_name or platform.system()
    bundled = _bundled_media_tool("ffmpeg", sys_name)
    if bundled is not None:
        return bundled

    found = which("ffmpeg")
    if found:
        return Path(found)

    for candidate in _media_tool_candidates("ffmpeg", sys_name):
        if candidate.is_file():
            return candidate

    return None


def detect_ffprobe(
    *,
    system_name: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> Path | None:
    """Locate ffprobe via env override, bundled bin dir, PATH, sibling of ffmpeg, and std paths."""
    env_override = os.environ.get("LIVE_CUT_FFPROBE_PATH")
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file():
            return candidate

    sys_name = system_name or platform.system()
    bundled = _bundled_media_tool("ffprobe", sys_name)
    if bundled is not None:
        return bundled

    found = which("ffprobe")
    if found:
        return Path(found)

    ffmpeg_bin = detect_ffmpeg(system_name=system_name, which=which)
    if ffmpeg_bin is not None:
        exe_name = "ffprobe.exe" if ffmpeg_bin.suffix.lower() == ".exe" else "ffprobe"
        sibling = ffmpeg_bin.parent / exe_name
        if sibling.is_file():
            return sibling

    for candidate in _media_tool_candidates("ffprobe", sys_name):
        if candidate.is_file():
            return candidate

    return None


def disk_free_gb(path: Path | str, *, stop_at: Path | None = None) -> float:
    """Return free disk space in GiB for ``path`` (climbing to nearest existing parent).

    On macOS, if ``path`` targets an external/network volume under ``/Volumes/<mount>`` whose
    mount directory does not exist, immediately return ``0.0`` instead of climbing to
    ``/Volumes`` (which would report free space on the internal system disk).
    """
    target = Path(path).expanduser()
    parts = target.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        mount_root = Path("/") / "Volumes" / parts[2]
        if not mount_root.exists():
            return 0.0

    stop_boundary = stop_at.expanduser() if stop_at is not None else None
    probe = target
    while not probe.exists():
        if stop_boundary is not None and probe == stop_boundary:
            return 0.0
        parent = probe.parent
        if parent == probe:
            break
        if stop_boundary is not None and parent == stop_boundary and not stop_boundary.exists():
            return 0.0
        probe = parent
    if not probe.exists():
        return 0.0
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return 0.0
    return round(usage.free / (1024**3), 2)
