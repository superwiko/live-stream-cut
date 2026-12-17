# LiveCut

**English** | [简体中文](./README_zh.md)

A lightweight macOS desktop tool for recording Douyin livestreams at maximum original quality and slicing clips in real time while watching.

[![Release](https://img.shields.io/github/v/release/superwiko/live-stream-cut)](https://github.com/superwiko/live-stream-cut/releases/latest)
[![Platform](https://img.shields.io/badge/macOS-Apple%20Silicon-black)](https://github.com/superwiko/live-stream-cut/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

## Features

- **Original-Quality Adaptive Recording**: Automatically selects the highest available stream quality and preserves the native portrait (`9:16`) or landscape (`16:9`) aspect ratio without stretching or re-encoding. Auto-reconnects on network drops while preserving already recorded footage.
- **One-Click Live Slicing & Post-Recut**: Press `C` or `Space` while watching to export an independent MP4 clip within seconds (ready for macOS QuickTime and CapCut / Jianying). Press `R` to reset the slice start cursor, fine-tune start/end timestamps afterward (fast lossless or frame-accurate), or export the full-session recording in one click.
- **Optional Local Offline Subtitles (Apple Silicon MLX)**: Download the local `Qwen3-ASR-1.7B` + `Silero VAD` component on demand inside **Settings → Auto Subtitles** (`设置 → 自动字幕`) to generate high-accuracy Chinese subtitles completely offline, with custom vocabulary/hotwords and `.srt` / `.txt` export.
- **Native macOS Desktop Experience & Bilingual UI**: Standalone single-Dock-icon native app (embedded Chromium—never spawns an external Chrome window), native menu bar tray with live recording timer, built-in **English / 简体中文** language switching (follows system language by default), standard macOS shortcuts (`⌘W`, `⌘,`, `⌘1/2/3`, `⌘B`), instant-save settings, and ~330 KB incremental in-app updates (never forces restarts while recording).

## Download & Install

Requires **Apple Silicon Mac (M1 / M2 / M3 / M4)** running macOS.

1. Download the latest `LiveCut-v*-arm64.dmg` from **[GitHub Releases](https://github.com/superwiko/live-stream-cut/releases/latest)**.
2. Open the `.dmg` and drag `LiveCut.app` into **Applications**.
3. Launch **LiveCut** from **Applications**.

### First Launch on macOS 15+ ("Unverified Developer" Notice)

Because this open-source build is not commercially notarized with Apple, macOS will block the first launch. Allow it once using either method:

- **Option 1 (Recommended)**: Dismiss the dialog → open **System Settings → Privacy & Security** → scroll to the bottom → click **Open Anyway** next to LiveCut and authenticate.
- **Option 2 (Terminal)**:
  ```bash
  xattr -cr /Applications/LiveCut.app
  ```

> On first launch, LiveCut automatically detects Chrome or Edge on your Mac. If neither is installed, you can install the built-in browser component in one click inside the setup wizard—no manual setup required.

## FAQ

**Q: Does closing the window stop an active recording?**  
No. LiveCut stays active in the macOS menu bar (showing a red dot and live timer while recording). Closing the window with `⌘W` or the red button keeps recording uninterrupted; click the menu bar item or Dock icon anytime to reopen the window.

**Q: Where are recordings and clips saved?**  
By default, files are stored in `~/.live-stream-cut/recordings/`. You can open it directly from the menu bar or change the folder (including external drives) in **Settings → Recording**.

**Q: Do I have to download the subtitle model?**  
No. Offline subtitles are completely optional (~1.9 GB). Without it, live monitoring, original-quality recording, real-time slicing, recutting, and full-session MP4 export all work out of the box. You can also choose a custom directory or uninstall the model component anytime.

## Build from Source

Requires Apple Silicon Mac, Python 3.12+, Node.js 20+, and FFmpeg 6.1+ (`brew install ffmpeg`).

```bash
# Install backend, frontend, and Electron desktop dependencies
make install

# Optional: install local MLX ASR dependencies
make install-asr

# Run in offline simulation mode (connect to sim:portrait or sim:landscape)
make dev-sim

# Run in real development mode (browser preview, isolated port & data dir)
make dev

# Run in native Electron desktop dev mode
make dev-electron

# Run full lint, typecheck, and test suite
make test

# Build Apple Silicon .app, .dmg, delta patch tarball, and manifest in dist/
make dmg
```

## License & Third-Party Notices

- Source code is licensed under the **[MIT License](./LICENSE)**.
- The standalone `ffmpeg` and `ffprobe` binaries bundled inside the `.dmg` are licensed under **GNU GPLv3**. See **[THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)** for full attributions and license details.
