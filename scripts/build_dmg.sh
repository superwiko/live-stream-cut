#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${ROOT_DIR}/backend/.venv/bin/python"
PYINSTALLER="${ROOT_DIR}/backend/.venv/bin/pyinstaller"
VERSION="${LIVE_CUT_VERSION:-0.1.3}"
RUNTIME_ABI="${LIVE_CUT_RUNTIME_ABI:-1}"
APP_NAME="LiveCut"
APP_BUNDLE="${ROOT_DIR}/dist/${APP_NAME}.app"
DMG_PATH="${ROOT_DIR}/dist/${APP_NAME}-v${VERSION}-arm64.dmg"
PATCH_PATH="${ROOT_DIR}/dist/${APP_NAME}-v${VERSION}-patch.tar.gz"
MANIFEST_PATH="${ROOT_DIR}/dist/${APP_NAME}-v${VERSION}-manifest.json"
BUILD_DIR="${ROOT_DIR}/packaging/build"
FFMPEG_BUNDLE_DIR="${BUILD_DIR}/ffmpeg_bundle"
PYI_WORK_DIR="${BUILD_DIR}/pyinstaller"
STAGING_DIR="${BUILD_DIR}/dmg_staging"
PATCH_STAGING_DIR="${BUILD_DIR}/patch_staging"
ICON_PATH="${ROOT_DIR}/packaging/${APP_NAME}.icns"

if [[ ! -x "${PYTHON}" ]]; then
  echo "ERROR: backend virtualenv python not found at ${PYTHON}" >&2
  exit 1
fi
if [[ ! -x "${PYINSTALLER}" ]]; then
  echo "ERROR: pyinstaller not found at ${PYINSTALLER} (install backend/requirements-packaging.txt)" >&2
  exit 1
fi

echo "==> [1/8] Building frontend/dist"
(cd "${ROOT_DIR}/frontend" && npm run build)

echo "==> [2/8] Generating ${ICON_PATH}"
"${PYTHON}" "${ROOT_DIR}/packaging/make_icon.py" --out "${ICON_PATH}"

echo "==> [3/8] Bundling & relocating standalone Apple Silicon ffmpeg/ffprobe"
"${PYTHON}" "${ROOT_DIR}/packaging/bundle_ffmpeg.py" --out "${FFMPEG_BUNDLE_DIR}"

echo "==> [4/8] Building ${APP_BUNDLE} via PyInstaller"
rm -rf "${APP_BUNDLE}" "${ROOT_DIR}/dist/${APP_NAME}" "${PYI_WORK_DIR}"
"${PYINSTALLER}" \
  --noconfirm \
  --clean \
  --distpath "${ROOT_DIR}/dist" \
  --workpath "${PYI_WORK_DIR}" \
  "${ROOT_DIR}/packaging/livecut.spec"

if [[ ! -d "${APP_BUNDLE}" ]]; then
  echo "ERROR: expected app bundle at ${APP_BUNDLE} was not created" >&2
  exit 1
fi

# Ensure bundled helper binaries retain executable permissions
for rel_bin in \
  "Contents/Frameworks/bin/ffmpeg" \
  "Contents/Frameworks/bin/ffprobe" \
  "Contents/Frameworks/playwright/driver/node"; do
  target="${APP_BUNDLE}/${rel_bin}"
  if [[ -f "${target}" && ! -L "${target}" ]]; then
    chmod 755 "${target}"
  fi
done

echo "==> [5/8] Ad-hoc signing ${APP_BUNDLE}"
# Sign standalone dylibs and helper executables first, then deep-sign the bundle
for dylib in "${APP_BUNDLE}"/Contents/Frameworks/lib/*.dylib; do
  if [[ -f "${dylib}" && ! -L "${dylib}" ]]; then
    chmod 755 "${dylib}"
    codesign --force --sign - "${dylib}"
  fi
done
for helper in \
  "${APP_BUNDLE}/Contents/Frameworks/bin/ffmpeg" \
  "${APP_BUNDLE}/Contents/Frameworks/bin/ffprobe" \
  "${APP_BUNDLE}/Contents/Frameworks/playwright/driver/node"; do
  if [[ -f "${helper}" && ! -L "${helper}" ]]; then
    codesign --force --sign - "${helper}"
  fi
done
codesign --force --deep --sign - "${APP_BUNDLE}"

# Post-sign sanity check: bundled ffmpeg/ffprobe have zero Homebrew / /usr/local deps and execute cleanly
echo "==> Verifying bundled ffmpeg/ffprobe and playwright driver inside ${APP_NAME}.app"
for tool in ffmpeg ffprobe; do
  tool_path="${APP_BUNDLE}/Contents/Frameworks/bin/${tool}"
  if [[ ! -x "${tool_path}" ]]; then
    echo "ERROR: ${tool} missing or not executable at ${tool_path}" >&2
    exit 1
  fi
  if otool -L "${tool_path}" | grep -E '/opt/homebrew|/usr/local' >/dev/null; then
    echo "ERROR: ${tool_path} still references Homebrew or /usr/local!" >&2
    otool -L "${tool_path}" >&2
    exit 1
  fi
  env -u DYLD_LIBRARY_PATH -u DYLD_FALLBACK_LIBRARY_PATH "${tool_path}" -version >/dev/null
done
if [[ -x "${APP_BUNDLE}/Contents/Frameworks/playwright/driver/node" ]]; then
  "${APP_BUNDLE}/Contents/Frameworks/playwright/driver/node" --version >/dev/null
fi

echo "==> [6/8] Preparing DMG staging directory"
rm -rf "${STAGING_DIR}" "${DMG_PATH}"
mkdir -p "${STAGING_DIR}"
ditto "${APP_BUNDLE}" "${STAGING_DIR}/${APP_NAME}.app"
ln -s /Applications "${STAGING_DIR}/Applications"
cp "${ROOT_DIR}/LICENSE" "${STAGING_DIR}/LICENSE"
cp "${ROOT_DIR}/THIRD_PARTY_NOTICES.md" "${STAGING_DIR}/THIRD_PARTY_NOTICES.md"

cat > "${STAGING_DIR}/首次打开说明.txt" <<'EOF'
LiveCut (Apple Silicon macOS) 首次打开说明
========================================

安装步骤：
1. 将 LiveCut.app 拖拽到右侧 Applications（应用程序）文件夹中。
2. 弹出镜像后，从「应用程序」中双击启动 LiveCut。

首次打开提示“无法验证开发者”或“Apple 无法验证”的处理方式（未公证版本）：

方式一（推荐，适用于 macOS 15 Sequoia 及以上）：
1. 先将 LiveCut.app 拖入「应用程序（Applications）」文件夹并双击运行一次；
2. 看到系统拦截弹窗后点击「完成 / 好」关闭弹窗；
3. 打开「系统设置 → 隐私与安全性」，拉到底部找到 LiveCut 拦截记录，点击「仍要打开」并输入本机密码确认，此后即可正常双击运行。

方式二（终端快捷命令，移除隔离属性）：
- 打开 macOS「终端」，执行以下命令：
  xattr -cr /Applications/LiveCut.app
- 执行完成后即可正常双击打开 LiveCut.app。

运行说明：
- 启动后会自动在本地 127.0.0.1:8790 提供服务并打开独立工作台窗口；
- 可通过顶部菜单栏「LiveCut」图标快速重新打开工作台、录像目录、日志目录或优雅退出；
- 开源许可及内置 FFmpeg（GPLv3）合规声明请见同目录 LICENSE 与 THIRD_PARTY_NOTICES.md。
EOF

echo "==> [7/8] Creating ${DMG_PATH}"
hdiutil create \
  -volname "${APP_NAME}" \
  -srcfolder "${STAGING_DIR}" \
  -ov \
  -format UDZO \
  "${DMG_PATH}"

echo "==> [8/8] Building delta patch archive & release manifest"
rm -rf "${PATCH_STAGING_DIR}" "${PATCH_PATH}" "${MANIFEST_PATH}"
"${PYTHON}" - "${ROOT_DIR}" "${PATCH_STAGING_DIR}" "${PATCH_PATH}" "${DMG_PATH}" "${MANIFEST_PATH}" "${VERSION}" "${RUNTIME_ABI}" <<'PYEOF'
from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import sys
import tarfile
from pathlib import Path

root_dir = Path(sys.argv[1]).resolve()
staging_dir = Path(sys.argv[2]).resolve()
patch_path = Path(sys.argv[3]).resolve()
dmg_path = Path(sys.argv[4]).resolve()
manifest_path = Path(sys.argv[5]).resolve()
version = sys.argv[6].strip()
runtime_abi = sys.argv[7].strip()


def ignore_junk(_directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in ("__pycache__", ".DS_Store") or name.endswith((".pyc", ".pyo")):
            ignored.add(name)
    return ignored


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(131_072):
            h.update(chunk)
    return h.hexdigest()


staging_dir.mkdir(parents=True, exist_ok=True)
shutil.copytree(root_dir / "backend" / "app", staging_dir / "backend" / "app", ignore=ignore_junk)
shutil.copytree(
    root_dir / "backend" / "resources",
    staging_dir / "backend" / "resources",
    ignore=ignore_junk,
)
shutil.copytree(root_dir / "frontend" / "dist", staging_dir / "frontend_dist", ignore=ignore_junk)

patch_info = {
    "version": version,
    "runtime_abi": runtime_abi,
    "built_at": dt.datetime.now(dt.UTC).isoformat(),
}
(staging_dir / "patch_info.json").write_text(
    json.dumps(patch_info, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
)

patch_path.parent.mkdir(parents=True, exist_ok=True)
with tarfile.open(patch_path, mode="w:gz") as tf:
    for item in sorted(staging_dir.rglob("*")):
        if item.is_symlink():
            continue
        rel = item.relative_to(staging_dir).as_posix()
        tf.add(item, arcname=rel, recursive=False)

manifest = {
    "version": version,
    "runtime_abi": runtime_abi,
    "patch": {
        "name": patch_path.name,
        "size": patch_path.stat().st_size,
        "sha256": sha256_file(patch_path),
    },
    "dmg": {
        "name": dmg_path.name,
        "size": dmg_path.stat().st_size,
        "sha256": sha256_file(dmg_path),
    },
}
manifest_path.write_text(
    json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
)
PYEOF

echo "==> Done!"
echo "    App:      ${APP_BUNDLE}"
echo "    DMG:      ${DMG_PATH}"
echo "    Patch:    ${PATCH_PATH}"
echo "    Manifest: ${MANIFEST_PATH}"
