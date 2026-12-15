# LiveCut (`live-stream-cut`)

面向 Apple Silicon macOS（M1 / M2 / M3 / M4）的原生横竖屏自适应、最高分辨率无损直播录制、实时一键切片与离线高精度字幕识别桌面工具。

[![Release](https://img.shields.io/github/v/release/superwiko/live-stream-cut)](https://github.com/superwiko/live-stream-cut/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

## 下载与安装（Apple Silicon macOS）

1. 前往 **[GitHub Releases](https://github.com/superwiko/live-stream-cut/releases/latest)** 下载最新版的 `LiveCut-v*-arm64.dmg`。
2. 双击挂载 `.dmg`，将 `LiveCut.app` 拖入「应用程序（Applications）」。
3. **首次打开说明（macOS 15 Sequoia 及以上）**：因安装包采用本地 ad-hoc 签名未做 Apple 开发者公证，首次双击若提示无法验证：
   - **方法一（推荐）**：关闭弹窗 → 打开「系统设置 → 隐私与安全性」→ 拉到底部点击「仍要打开」。
   - **方法二（终端放行）**：
     ```bash
     xattr -cr /Applications/LiveCut.app
     ```

> **环境要求**：仅需 Apple Silicon macOS；安装包已内置 FFmpeg 8.1，首次打开会通过引导向导自动检测 Chrome / Edge，或通过国内镜像一键安装内置 Chromium。本地字幕模型为**可选项**，不下载也可正常使用录播、切片与母带导出。

## 核心特性

1. **原生画幅 + 最高清晰度**：自动解析抖音直播间 `stream_data` 全档位并经 `ffprobe` 实测排序，优先锁定 `ORIGIN` 原画，竖屏原生录竖屏、横屏录横屏，完整透传旋转元数据。
2. **单流中继零中断**：后端单进程拉流并实时推送前端 `mpegts.js` 自适应画布预览，同时旁路写入流式 FLV 母带（3 秒 GOP 预缓冲、PTS 归零、断线指数退避自动续录与崩溃恢复），开录和停录均不中断预览。
3. **边看边切、即时出片**：
   - 录制中按 **`C`** 或 **`Space`** 一键切片，异步导出独立 `.mp4`（HEVC 自动补齐 `-tag:v hvc1 -movflags +faststart`，原生兼容 macOS 与剪映）；
   - 按 **`R`** 重置切片起点跳过无关片段；
   - 支持极速无损（`copy`）与 Apple Silicon VideoToolbox 硬件精准帧（`smart_cut`）双模式、事后二次微调重切（recut）以及整场母带导出 MP4。
4. **可选离线高精度字幕引擎**：集成 `Silero VAD` + `Qwen3-ASR-1.7B-6bit`（Apple Silicon MLX），支持 `.txt` 自定义专有名词热词表导入/导出，自动输出 `.srt` / `.txt` / `.transcript.json`，支持在播放器内点击字幕精准跳转。
5. **国内直连与在线升级**：拉流直连剥离代理；模型下载默认走 `hf-mirror.com`（自动禁用 Xet 绕过），内置 Chromium 安装默认走 `npmmirror`；设置页支持检查 GitHub Releases 更新、在线下载校验安装包并由用户自行选择「立即重启生效」或「先不重启」。

## 从源码开发与打包

### 依赖要求
- Apple Silicon macOS
- Python 3.12+、Node.js 20+、FFmpeg 6.1+（Homebrew：`brew install ffmpeg`）

### 常用命令

```bash
# 安装后端与前端依赖
make install

# 可选：安装本地 MLX 离线字幕引擎依赖
make install-asr

# 离线模拟模式启动（可连接 sim:portrait 或 sim:landscape 测试横竖屏录制切片）
make dev-sim

# 真实开发模式启动（后端 127.0.0.1:8791 / 前端 127.0.0.1:5175 / 数据目录 ~/.live-stream-cut-dev，与生产版 8790 彻底隔离）
make dev

# 运行全量检查与测试（ruff / mypy --strict / pytest / eslint / tsc / vite build）
make test

# 构建 Apple Silicon macOS 安装包（dist/LiveCut-v0.1.1-arm64.dmg）
make dmg
```

## 许可证与第三方组件

- 本项目应用源码基于 **[MIT License](./LICENSE)** 开源。
- 桌面安装包内附带的独立可执行文件 `ffmpeg` / `ffprobe` 遵循 **GNU GPLv3**，详细第三方开源声明与源码获取方式见 **[THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)**。
