# LiveCut (`live-stream-cut`)

面向 Apple Silicon macOS 的原生横竖屏自适应、最高分辨率无损直播录制、实时一键切片与离线高精度字幕识别桌面工具。

- **产品需求文档**：[`PRD.md`](./PRD.md)（V1.0）
- **工程实现规范**：[`SPEC.md`](./SPEC.md)（V1.0）
- **许可证与第三方声明**：[`LICENSE`](./LICENSE) · [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md)

## 核心特性

1. **原生画幅 + 最高分辨率**：自动解析抖音直播间全档位 `stream_data`，按有效像素、帧率与码率排序并经 `ffprobe` 实测锁定最高清晰度（优先 `ORIGIN`），原生竖屏录竖屏、横屏录横屏，完整透传旋转元数据。
2. **单流中继零中断**：后端单进程拉流，一路经 `/ws/stream` 推送前端 `mpegts.js` 自适应画布预览，一路旁路写入流式 FLV 母带（带 3 秒 GOP 预缓冲与 PTS 归零），开录与停录均不中断预览。
3. **边看边切、即时出片**：录制中随时点击「立即切片」（快捷键 `C` / `Space`），异步导出 `[上个开录点或上个切点, 当前切点]` 的独立 `.mp4`（支持极速无损 `copy` 与 Apple Silicon VideoToolbox 精准帧 `smart_cut`，HEVC 强制附 `-tag:v hvc1 -movflags +faststart` 兼容 macOS），支持「重置起点」（`R`）跳过无关内容与整场母带导出 MP4。
4. **可选离线高精度字幕引擎**：集成 `Silero VAD` + `Qwen3-ASR-1.7B-6bit`（MLX），支持自定义专有名词热词表（`.txt` 导入/导出），输出 `.srt` / `.txt` / `.transcript.json` 并支持播放器内点击字幕精准跳转。ASR 模型为**可选项**，未安装模型时可正常使用录播、切片与母带导出。
5. **开箱即用与国内直连**：支持打成 Apple Silicon macOS 独立 `.app` / `.dmg` 安装包（内置 FFmpeg 8.1），首启向导自动检测系统 Chrome / Edge 或通过国内镜像一键补齐内置 Chromium，模型下载默认走国内镜像（`hf-mirror.com`），无需代理即可使用。

## 开发模式端口与目录

| 运行模式 | 命令 | 后端 | 前端 | 数据目录 |
| :--- | :--- | :--- | :--- | :--- |
| 真实抖音直播间 | `make dev` | `127.0.0.1:8790` | `127.0.0.1:5175` | `~/.live-stream-cut` |
| 离线模拟流（竖/横屏） | `make dev-sim` | `127.0.0.1:8790` | `127.0.0.1:5175` | `~/.live-stream-cut-sim` |

## 快速开始

```bash
# 安装后端与前端依赖（需要 Python 3.12、Node >= 20、FFmpeg >= 6.1）
make install

# 可选：安装本地 MLX ASR 字幕引擎依赖
make install-asr

# 离线模拟模式启动（可连接 sim:portrait 或 sim:landscape 测试横竖屏录制切片）
make dev-sim

# 真实模式启动
make dev

# 运行全量校验与测试（ruff / mypy --strict / pytest / eslint / tsc / vite build）
make test

# 构建 Apple Silicon macOS 安装包（dist/LiveCut-v0.1.0-arm64.dmg）
make dmg
```
