#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${ROOT_DIR}/backend/.venv/bin/python"
PYINSTALLER="${ROOT_DIR}/backend/.venv/bin/pyinstaller"
DESKTOP_DIR="${ROOT_DIR}/desktop"
ELECTRON_PACKAGER="${DESKTOP_DIR}/node_modules/.bin/electron-packager"

VERSION="${LIVE_CUT_VERSION:-0.2.1}"
RUNTIME_ABI="${LIVE_CUT_RUNTIME_ABI:-3}"
APP_NAME="LiveCut"
BACKEND_NAME="LiveCutBackend"
APP_BUNDLE="${ROOT_DIR}/dist/${APP_NAME}.app"
BACKEND_DIST_DIR="${ROOT_DIR}/dist/${BACKEND_NAME}"
DMG_PATH="${ROOT_DIR}/dist/${APP_NAME}-v${VERSION}-arm64.dmg"
PATCH_PATH="${ROOT_DIR}/dist/${APP_NAME}-v${VERSION}-patch.tar.gz"
MANIFEST_PATH="${ROOT_DIR}/dist/${APP_NAME}-v${VERSION}-manifest.json"

BUILD_DIR="${ROOT_DIR}/packaging/build"
FFMPEG_BUNDLE_DIR="${BUILD_DIR}/ffmpeg_bundle"
PYI_WORK_DIR="${BUILD_DIR}/pyinstaller"
ELECTRON_OUT_DIR="${BUILD_DIR}/electron_out"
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
if [[ ! -d "${DESKTOP_DIR}/node_modules" || ! -x "${ELECTRON_PACKAGER}" ]]; then
  echo "ERROR: desktop dependencies missing at ${DESKTOP_DIR}/node_modules (run 'make install-desktop' first)" >&2
  exit 1
fi

echo "==> [1/8] Building frontend/dist"
(cd "${ROOT_DIR}/frontend" && npm run build)

echo "==> [2/8] Generating ${ICON_PATH} and tray template icons"
"${PYTHON}" "${ROOT_DIR}/packaging/make_icon.py" \
  --out "${ICON_PATH}" \
  --tray-dir "${DESKTOP_DIR}/assets"

echo "==> [3/8] Bundling & relocating standalone Apple Silicon ffmpeg/ffprobe"
"${PYTHON}" "${ROOT_DIR}/packaging/bundle_ffmpeg.py" --out "${FFMPEG_BUNDLE_DIR}"

echo "==> [4/8] Building headless PyInstaller backend sidecar (${BACKEND_DIST_DIR})"
rm -rf "${BACKEND_DIST_DIR}" "${PYI_WORK_DIR}"
LIVE_CUT_VERSION="${VERSION}" "${PYINSTALLER}" \
  --noconfirm \
  --clean \
  --distpath "${ROOT_DIR}/dist" \
  --workpath "${PYI_WORK_DIR}" \
  "${ROOT_DIR}/packaging/livecut.spec"

if [[ ! -x "${BACKEND_DIST_DIR}/${BACKEND_NAME}" ]]; then
  echo "ERROR: expected backend binary at ${BACKEND_DIST_DIR}/${BACKEND_NAME} was not created" >&2
  exit 1
fi

echo "==> [5/8] Assembling native arm64 Electron ${APP_BUNDLE} with bundled backend sidecar"
rm -rf "${ELECTRON_OUT_DIR}" "${APP_BUNDLE}"
mkdir -p "${ELECTRON_OUT_DIR}" "${ROOT_DIR}/dist"

"${ELECTRON_PACKAGER}" "${DESKTOP_DIR}" "${APP_NAME}" \
  --platform=darwin \
  --arch=arm64 \
  --out="${ELECTRON_OUT_DIR}" \
  --icon="${ICON_PATH}" \
  --app-bundle-id="com.livecut.desktop" \
  --app-version="${VERSION}" \
  --build-version="${VERSION}" \
  --no-prune \
  --ignore='^/node_modules($|/)' \
  --ignore='^/dist($|/)' \
  --ignore='^/package-lock\.json$' \
  --overwrite

PACKAGED_ELECTRON_APP="${ELECTRON_OUT_DIR}/${APP_NAME}-darwin-arm64/${APP_NAME}.app"
if [[ ! -d "${PACKAGED_ELECTRON_APP}" ]]; then
  echo "ERROR: expected Electron app bundle at ${PACKAGED_ELECTRON_APP} was not created" >&2
  exit 1
fi

ditto "${PACKAGED_ELECTRON_APP}" "${APP_BUNDLE}"

BACKEND_IN_APP="${APP_BUNDLE}/Contents/Resources/backend"
INTERNAL_IN_APP="${BACKEND_IN_APP}/_internal"
mkdir -p "${APP_BUNDLE}/Contents/Resources"
rm -rf "${BACKEND_IN_APP}"
ditto "${BACKEND_DIST_DIR}" "${BACKEND_IN_APP}"
cp "${ROOT_DIR}/LICENSE" "${APP_BUNDLE}/Contents/Resources/LICENSE"
cp "${ROOT_DIR}/THIRD_PARTY_NOTICES.md" "${APP_BUNDLE}/Contents/Resources/THIRD_PARTY_NOTICES.md"

echo "==> [6/8] Setting executable permissions & ad-hoc signing ${APP_BUNDLE}"
for rel_bin in \
  "Contents/Resources/backend/${BACKEND_NAME}" \
  "Contents/Resources/backend/_internal/bin/ffmpeg" \
  "Contents/Resources/backend/_internal/bin/ffprobe" \
  "Contents/Resources/backend/_internal/playwright/driver/node"; do
  target="${APP_BUNDLE}/${rel_bin}"
  if [[ -f "${target}" && ! -L "${target}" ]]; then
    chmod 755 "${target}"
  fi
done

# Sign standalone dylibs and helper executables first
for dylib in "${INTERNAL_IN_APP}"/lib/*.dylib; do
  if [[ -f "${dylib}" && ! -L "${dylib}" ]]; then
    chmod 755 "${dylib}"
    codesign --force --sign - "${dylib}"
  fi
done

for helper in \
  "${INTERNAL_IN_APP}/bin/ffmpeg" \
  "${INTERNAL_IN_APP}/bin/ffprobe" \
  "${INTERNAL_IN_APP}/playwright/driver/node" \
  "${BACKEND_IN_APP}/${BACKEND_NAME}"; do
  if [[ -f "${helper}" && ! -L "${helper}" ]]; then
    codesign --force --sign - "${helper}"
  fi
done

# Sign nested Electron frameworks and helper apps inside-out before signing the outer bundle
for fw in "${APP_BUNDLE}"/Contents/Frameworks/*.framework; do
  if [[ -d "${fw}" ]]; then
    codesign --force --deep --sign - "${fw}"
  fi
done
for helper_app in "${APP_BUNDLE}"/Contents/Frameworks/*.app; do
  if [[ -d "${helper_app}" ]]; then
    codesign --force --deep --sign - "${helper_app}"
  fi
done

codesign --force --deep --sign - "${APP_BUNDLE}"

echo "==> [7/8] Verifying bundled ffmpeg/ffprobe and playwright driver inside ${APP_NAME}.app"
if [[ ! -x "${BACKEND_IN_APP}/${BACKEND_NAME}" ]]; then
  echo "ERROR: ${BACKEND_NAME} missing or not executable inside ${APP_BUNDLE}" >&2
  exit 1
fi
if [[ ! -f "${APP_BUNDLE}/Contents/Resources/app/main.js" ]]; then
  echo "ERROR: Electron main.js missing inside ${APP_BUNDLE}/Contents/Resources/app" >&2
  exit 1
fi

for tool in ffmpeg ffprobe; do
  tool_path="${INTERNAL_IN_APP}/bin/${tool}"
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

if [[ -x "${INTERNAL_IN_APP}/playwright/driver/node" ]]; then
  "${INTERNAL_IN_APP}/playwright/driver/node" --version >/dev/null
else
  echo "ERROR: playwright driver node missing at ${INTERNAL_IN_APP}/playwright/driver/node" >&2
  exit 1
fi

echo "==> [8/8] Staging DMG, creating ${DMG_PATH}, and building ABI=${RUNTIME_ABI} patch & manifest"
rm -rf "${STAGING_DIR}" "${DMG_PATH}"
mkdir -p "${STAGING_DIR}"
ditto "${APP_BUNDLE}" "${STAGING_DIR}/${APP_NAME}.app"
ln -s /Applications "${STAGING_DIR}/Applications"
cp "${ROOT_DIR}/LICENSE" "${STAGING_DIR}/LICENSE"
cp "${ROOT_DIR}/THIRD_PARTY_NOTICES.md" "${STAGING_DIR}/THIRD_PARTY_NOTICES.md"

cat > "${STAGING_DIR}/首次打开说明.txt" <<'EOF'
LiveCut（Apple Silicon Mac）首次打开说明
========================================

安装步骤：
1. 将 LiveCut.app 拖入右侧「应用程序（Applications）」文件夹。
2. 打开「应用程序」文件夹，双击 LiveCut 即可进入原生桌面窗口。

首次打开提示“无法验证开发者”或“Apple 无法验证”怎么办？

方式一（推荐，适用于 macOS 15 及以上）：
1. 看到系统拦截弹窗后，点击「完成 / 好」关闭弹窗；
2. 打开「系统设置 → 隐私与安全性」，拉到底部找到 LiveCut 提示；
3. 点击「仍要打开」并输入本机密码确认，此后即可正常双击打开。

方式二（终端一行放行）：
打开「终端」，粘贴执行以下命令即可：
  xattr -cr /Applications/LiveCut.app

日常使用说明：
- LiveCut 为独立原生 macOS 桌面应用，支持顶部菜单栏常驻图标与实时录制时长显示。
- 点击窗口关闭按钮或按 ⌘W 会将窗口隐藏至后台，正在进行的直播录制不会中断；点击 Dock 图标或顶部菜单栏图标可随时重新唤出窗口。
- 首次启动会自动检测本机 Chrome / Edge 浏览器；若未安装，可在欢迎页一键安装内置组件，开箱即用。
- 如需彻底退出，请按 ⌘Q 或点击顶部菜单栏「退出 LiveCut」（录制中会弹窗二次确认，防止误关）。
- 开源许可及内置 FFmpeg（GPLv3）声明见同目录 LICENSE 与 THIRD_PARTY_NOTICES.md。
EOF

hdiutil create \
  -volname "${APP_NAME}" \
  -srcfolder "${STAGING_DIR}" \
  -ov \
  -format UDZO \
  "${DMG_PATH}"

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
