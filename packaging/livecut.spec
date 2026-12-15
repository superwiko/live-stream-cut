# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for Apple Silicon macOS LiveCut.app (--onedir bundle)."""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parent
BACKEND_DIR = REPO_ROOT / "backend"
FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"
RESOURCES_DIR = BACKEND_DIR / "resources"
MIGRATIONS_DIR = BACKEND_DIR / "app" / "db" / "migrations"
FFMPEG_BUNDLE_DIR = SPEC_DIR / "build" / "ffmpeg_bundle"
ICON_PATH = SPEC_DIR / "LiveCut.icns"
LICENSE_PATH = REPO_ROOT / "LICENSE"
THIRD_PARTY_NOTICES_PATH = REPO_ROOT / "THIRD_PARTY_NOTICES.md"

if not (FRONTEND_DIST / "index.html").is_file():
    raise SystemExit(f"ERROR: frontend dist missing at {FRONTEND_DIST} (run npm run build first)")
if not (FFMPEG_BUNDLE_DIR / "bin" / "ffmpeg").is_file():
    raise SystemExit(
        f"ERROR: relocated ffmpeg bundle missing at {FFMPEG_BUNDLE_DIR} "
        "(run packaging/bundle_ffmpeg.py first)"
    )
if not ICON_PATH.is_file():
    raise SystemExit(f"ERROR: icon missing at {ICON_PATH} (run packaging/make_icon.py first)")
if not LICENSE_PATH.is_file():
    raise SystemExit(f"ERROR: LICENSE missing at {LICENSE_PATH}")
if not THIRD_PARTY_NOTICES_PATH.is_file():
    raise SystemExit(f"ERROR: THIRD_PARTY_NOTICES.md missing at {THIRD_PARTY_NOTICES_PATH}")


def _tree_datas(src_dir: Path, dest_prefix: str) -> list[tuple[str, str]]:
    """Collect every file under ``src_dir`` preserving relative subdirectories."""
    entries: list[tuple[str, str]] = []
    for path in sorted(src_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_parent = path.parent.relative_to(src_dir)
        dest = str(Path(dest_prefix) / rel_parent) if str(rel_parent) != "." else dest_prefix
        entries.append((str(path), dest))
    return entries


def _static_package_modules(
    pkg_root: Path,
    pkg_name: str,
    *,
    allowed_subdirs: set[str] | None = None,
    skip_dirs: set[str] | None = None,
) -> list[str]:
    """Enumerate Python module names from disk without executing/importing submodules."""
    modules: list[str] = [pkg_name]
    ignored = {"__pycache__", "tests", "test", *(skip_dirs or set())}

    for py_file in sorted(pkg_root.rglob("*.py")):
        rel = py_file.relative_to(pkg_root)
        parts = rel.parts
        if any(part in ignored or part.startswith(".") for part in parts[:-1]):
            continue
        if allowed_subdirs is not None and len(parts) > 1 and parts[0] not in allowed_subdirs:
            continue
        if py_file.name == "__init__.py":
            mod_parts = parts[:-1]
        else:
            mod_parts = (*parts[:-1], py_file.stem)
        if mod_parts:
            modules.append(".".join((pkg_name, *mod_parts)))
    return sorted(set(modules))


def _find_package_dir(pkg_name: str) -> Path | None:
    spec = importlib.util.find_spec(pkg_name)
    if spec is None:
        return None
    locs = list(spec.submodule_search_locations or [])
    if locs:
        return Path(locs[0]).resolve()
    if spec.origin:
        return Path(spec.origin).resolve().parent
    return None


def _safe_copy_metadata(dist_name: str) -> list[tuple[str, str]]:
    try:
        return copy_metadata(dist_name)
    except Exception:
        return []


def _safe_collect_data(pkg_name: str, **kwargs: object) -> list[tuple[str, str]]:
    if importlib.util.find_spec(pkg_name) is None:
        return []
    return collect_data_files(pkg_name, **kwargs)


def _safe_collect_binaries(pkg_name: str) -> list[tuple[str, str]]:
    if importlib.util.find_spec(pkg_name) is None:
        return []
    return collect_dynamic_libs(pkg_name)


# --- 1. Application assets ---
datas: list[tuple[str, str]] = []
datas += _tree_datas(FRONTEND_DIST, "frontend_dist")
datas += _tree_datas(RESOURCES_DIR, "resources")
datas += _tree_datas(MIGRATIONS_DIR, "app/db/migrations")
datas += [
    (str(LICENSE_PATH), "."),
    (str(THIRD_PARTY_NOTICES_PATH), "."),
]
# NOTE: Relocated ffmpeg_bundle/bin and ffmpeg_bundle/lib are copied directly into
# Contents/Frameworks/ after BUNDLE assembly below so PyInstaller's Mach-O reclassifier
# does not rewrite @loader_path/../lib/*.dylib into @rpath or duplicate the dylibs.

# --- 2. Third-party runtime data & dynamic libraries ---
binaries: list[tuple[str, str]] = []

# MLX (namespace package containing mlx/lib/mlx.metallib and libmlx.dylib)
mlx_dir = _find_package_dir("mlx")
if mlx_dir is not None:
    for metallib in sorted(mlx_dir.rglob("*.metallib")):
        rel_dir = str(Path("mlx") / metallib.parent.relative_to(mlx_dir))
        datas.append((str(metallib), rel_dir))
    binaries += _safe_collect_binaries("mlx")

# ONNX Runtime (Silero VAD)
datas += _safe_collect_data("onnxruntime")
binaries += _safe_collect_binaries("onnxruntime")

# Playwright (driver/node + driver/package/cli.js + protocol files)
pw_dir = _find_package_dir("playwright")
if pw_dir is not None and (pw_dir / "driver").is_dir():
    datas += _tree_datas(pw_dir / "driver", "playwright/driver")

# Audio / ML / Tokenizer / HTTP runtime data
for data_pkg in (
    "mlx_audio",
    "transformers",
    "tokenizers",
    "huggingface_hub",
    "certifi",
    "rumps",
    "soundfile",
    "safetensors",
):
    datas += _safe_collect_data(data_pkg)

for bin_pkg in ("tokenizers", "safetensors", "soundfile", "soxr", "numpy", "scipy"):
    binaries += _safe_collect_binaries(bin_pkg)

for meta_pkg in (
    "mlx",
    "mlx-audio",
    "onnxruntime",
    "playwright",
    "transformers",
    "tokenizers",
    "huggingface-hub",
    "safetensors",
    "numpy",
    "uvicorn",
    "fastapi",
    "pydantic",
    "aiosqlite",
    "websockets",
    "rumps",
):
    datas += _safe_copy_metadata(meta_pkg)

# --- 3. Hidden imports ---
hiddenimports: list[str] = ["overlay_bootstrap"]
hiddenimports += _static_package_modules(BACKEND_DIR / "app", "app")
hiddenimports += collect_submodules("mlx")

mlx_audio_dir = _find_package_dir("mlx_audio")
if mlx_audio_dir is not None:
    hiddenimports += _static_package_modules(
        mlx_audio_dir,
        "mlx_audio",
        allowed_subdirs={"stt", "vad", "quantization"},
    )

hiddenimports += [
    # Uvicorn dynamic loaders
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.protocols.websockets.wsproto_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    # Async & Web stack
    "websockets",
    "websockets.legacy",
    "websockets.legacy.server",
    "aiosqlite",
    "sqlite3",
    "pydantic",
    "pydantic_core",
    "httpx",
    "httpcore",
    "anyio",
    "anyio._backends._asyncio",
    "ulid",
    # Playwright
    "playwright",
    "playwright.async_api",
    "playwright.sync_api",
    "playwright._impl._driver",
    # ASR & ML
    "onnxruntime",
    "onnxruntime.capi._pybind_state",
    "numpy",
    "transformers",
    "transformers.models.auto",
    "transformers.models.qwen2",
    "transformers.models.qwen3",
    "transformers.models.whisper",
    "tokenizers",
    "huggingface_hub",
    "huggingface_hub.hf_api",
    "huggingface_hub._snapshot_download",
    "safetensors",
    "safetensors.numpy",
    # macOS menu bar
    "rumps",
    "objc",
    "Foundation",
    "AppKit",
]

excludes = [
    "pytest",
    "pytest_asyncio",
    "_pytest",
    "mypy",
    "ruff",
    "tkinter",
    "_tkinter",
    "matplotlib",
    "IPython",
    "jupyter",
    "notebook",
]

a = Analysis(
    [str(BACKEND_DIR / "desktop_entry.py")],
    pathex=[str(BACKEND_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LiveCut",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch="arm64",
    codesign_identity="-",
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="LiveCut",
)

APP_VERSION = os.environ.get("LIVE_CUT_VERSION", "0.1.3").strip() or "0.1.3"

app = BUNDLE(
    coll,
    name="LiveCut.app",
    icon=str(ICON_PATH),
    bundle_identifier="com.livecut.desktop",
    version=APP_VERSION,
    info_plist={
        "CFBundleName": "LiveCut",
        "CFBundleDisplayName": "LiveCut",
        "CFBundleIdentifier": "com.livecut.desktop",
        "CFBundleVersion": APP_VERSION,
        "CFBundleShortVersionString": APP_VERSION,
        "CFBundlePackageType": "APPL",
        "NSHighResolutionCapable": True,
        "LSUIElement": False,
        "LSMinimumSystemVersion": "13.0",
    },
)

# Copy pre-relocated standalone ffmpeg/ffprobe + dylibs verbatim into Contents/Frameworks/{bin,lib}
# (sys._MEIPASS points to Contents/Frameworks in PyInstaller 6 macOS .app bundles).
_frameworks_dir = Path(DISTPATH).resolve() / "LiveCut.app" / "Contents" / "Frameworks"
_resources_dir = Path(DISTPATH).resolve() / "LiveCut.app" / "Contents" / "Resources"
for _subdir in ("bin", "lib"):
    _src_sub = FFMPEG_BUNDLE_DIR / _subdir
    _dst_sub = _frameworks_dir / _subdir
    if _dst_sub.exists():
        shutil.rmtree(_dst_sub)
    shutil.copytree(_src_sub, _dst_sub)

_resources_dir.mkdir(parents=True, exist_ok=True)
shutil.copy2(LICENSE_PATH, _resources_dir / "LICENSE")
shutil.copy2(THIRD_PARTY_NOTICES_PATH, _resources_dir / "THIRD_PARTY_NOTICES.md")

