# Third-Party Notices & Open-Source Licenses

LiveCut incorporates or distributes third-party open-source software components.
The LiveCut application source code itself is licensed under the MIT License (see `LICENSE`).
The third-party components listed below remain governed by their own respective licenses.

---

## 1. FFmpeg & FFprobe (GNU General Public License v3.0 — GPLv3)

Packaged macOS releases of LiveCut (`LiveCut.app`) bundle standalone `ffmpeg` and `ffprobe`
command-line executables along with their relocated dynamic libraries. LiveCut invokes these
executables strictly as external subprocesses and does not link against FFmpeg libraries in-process.

The bundled FFmpeg/FFprobe binaries are built with GPLv3-enabled components, including:

```text
--enable-gpl --enable-version3 --enable-libx264 --enable-libx265
```

You can inspect the exact build configuration of the bundled binary at any time by running:

```bash
/Applications/LiveCut.app/Contents/Frameworks/bin/ffmpeg -version
```

### GNU GPL v3 Notice

> FFmpeg is free software; you can redistribute it and/or modify it under the terms of the
> GNU General Public License as published by the Free Software Foundation; either version 3
> of the License, or (at your option) any later version.
>
> FFmpeg is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
> without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
> See the GNU General Public License for more details.
>
> Full license text: <https://www.gnu.org/licenses/gpl-3.0.txt>

### Official Upstream Source Code

- **FFmpeg**: <https://ffmpeg.org/download.html>
- **x264 (`libx264`)**: <https://www.videolan.org/developers/x264.html>
- **x265 (`libx265`)**: <https://bitbucket.org/multicoreware/x265_git>

### Written Offer for Corresponding Source Code (GPLv3 Section 6(b))

In compliance with Section 6(b) of the GNU General Public License v3.0, we offer to provide,
valid for at least three (3) years from the date of distribution of any LiveCut binary release,
a complete machine-readable copy of the corresponding source code for the bundled FFmpeg,
x264, x265, and related GPL-licensed libraries used to build the distributed executables,
at no charge beyond the reasonable cost of physically performing source distribution (or
free of charge via electronic download). Requests may be submitted via the LiveCut project
repository issue tracker or distribution channel.

---

## 2. Other Key Open-Source Components

| Component | Purpose in LiveCut | License | Reference |
| --- | --- | --- | --- |
| **Qwen3-ASR** (`mlx-community/Qwen3-ASR-1.7B-6bit`) | Optional local offline speech-to-text model (downloaded on user demand) | Apache-2.0 | <https://www.apache.org/licenses/LICENSE-2.0> |
| **Silero VAD** (`snakers4/silero-vad`) | Optional local voice activity detection ONNX model | MIT | <https://github.com/snakers4/silero-vad> |
| **MLX & mlx-audio** | Apple Silicon machine learning runtime & audio inference | MIT | <https://github.com/ml-explore/mlx> |
| **ONNX Runtime** | Silero VAD ONNX inference runtime | MIT | <https://github.com/microsoft/onnxruntime> |
| **Playwright & Chromium** | Stream URL discovery & optional browser runtime | Apache-2.0 (Playwright) / BSD-3-Clause & Chromium open-source licenses | <https://github.com/microsoft/playwright-python> |
| **FastAPI, Starlette, Uvicorn, Pydantic** | Local HTTP / WebSocket backend server | MIT / BSD-3-Clause | <https://fastapi.tiangolo.com> |
| **React, Vite, Tailwind CSS, mpegts.js** | Desktop Web UI & live FLV preview | MIT / Apache-2.0 | <https://react.dev> |
| **rumps** | macOS menu bar launcher integration | BSD-3-Clause | <https://github.com/jaredks/rumps> |
