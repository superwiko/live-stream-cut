# LiveCut

[English](./README.md) | **简体中文**

把抖音直播录成原画，边看边一键切片的 Mac 桌面工具。

[![Release](https://img.shields.io/github/v/release/superwiko/live-stream-cut)](https://github.com/superwiko/live-stream-cut/releases/latest)
[![Platform](https://img.shields.io/badge/macOS-Apple%20Silicon-black)](https://github.com/superwiko/live-stream-cut/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

## 能做什么

- **原画录制，横竖屏原样保留**：自动选择直播间最高清晰度原画，竖屏播就录竖屏、横屏播就录横屏，不拉伸也不降画质；网络波动时会自动重连并保留已录内容。
- **边看边一键切片，立即可用**：看到精彩片段按 `C` 或空格键，几秒内导出独立 MP4（直接兼容 macOS 播放与剪映剪辑）；按 `R` 可重置切片起点，录完后也能对每段切片二次调整起止时间（快速无损 / 精准到帧），或一键导出整场录像。
- **可选本地自动字幕**：需要整理文案或加字幕时，可在「设置 → 自动字幕」一键安装离线字幕组件（Apple Silicon MLX 本地运行 `Qwen3-ASR-1.7B`），支持自定义存放目录、安全卸载、导出 SRT / 纯文本以及专有名词热词表。
- **独立原生 Mac 桌面体验与中英双语**：基于内嵌 Chromium 的独立原生桌面壳（单 Dock 图标，不再拉起外部 Chrome 窗口），支持顶部菜单栏常驻与红点录制计时、内置 **简体中文 / English** 界面切换（默认跟随系统语言）、常用 macOS 快捷键（`⌘W`、`⌘,`、`⌘1/2/3`、`⌘B`）、设置即时保存，以及约 330 KB 的静默增量热更新（绝不在录制时强制重启）。

## 下载与安装

仅支持 **Apple Silicon Mac（M1 / M2 / M3 / M4）**。

1. 前往 **[GitHub Releases](https://github.com/superwiko/live-stream-cut/releases/latest)** 下载最新的 `LiveCut-v*-arm64.dmg`。
2. 双击打开安装包，将 `LiveCut.app` 拖入「应用程序」文件夹。
3. 打开「应用程序」文件夹，双击 `LiveCut` 启动。

### 首次打开提示「无法验证开发者」怎么办？（macOS 15 及以上）

安装包暂未做 Apple 商业公证，首次打开会弹出系统安全提示，按下面任一方式放行一次即可：

- **方法一（推荐）**：先关闭弹窗 → 打开「系统设置 → 隐私与安全性」→ 滑到底部找到 LiveCut 提示 → 点击「仍要打开」并输入开机密码。
- **方法二（终端命令）**：打开「终端」粘贴并回车：
  ```bash
  xattr -cr /Applications/LiveCut.app
  ```

> 首次打开时，LiveCut 会自动检测本机的 Chrome 或 Edge 浏览器；如果电脑里没有安装，界面内点一下按钮即可一键安装内置组件，不需要手动配置任何环境。

## 常见问题

**Q：关掉窗口后，录制会停吗？**  
不会。LiveCut 运行时会在屏幕顶部菜单栏显示 `LiveCut`（录制时会显示红点和计时），关闭窗口后它仍在后台继续录制；点击菜单栏的 `LiveCut` 或 Dock 图标就能重新打开窗口。

**Q：录下来的视频和切片存在哪里？**  
默认保存在个人主目录下的 `~/.live-stream-cut/recordings/`，你可以在菜单栏点击「打开录像文件夹」直接打开，也可以在「设置 → 录制」里修改保存位置（支持外接硬盘）。

**Q：自动字幕一定要装吗？**  
不需要。自动字幕是完全可选的功能（约 1.9 GB），不安装也可以正常看直播、录原画、一键切片和导出整场录像；已安装后也可以随时更改目录或卸载。

---

## 开发者从源码运行

需要 Apple Silicon Mac、Python 3.12+、Node.js 20+、FFmpeg 6.1+（`brew install ffmpeg`）。

```bash
# 安装后端、前端与 Electron 原生桌面依赖
make install

# 可选：安装本地 MLX 自动字幕运行依赖
make install-asr

# 离线模拟模式启动（可连接 sim:portrait 或 sim:landscape 测试）
make dev-sim

# 真实开发模式启动（浏览器预览，与正式版端口和数据目录完全隔离）
make dev

# 原生 Electron 桌面壳开发模式启动
make dev-electron

# 运行全量检查与测试
make test

# 构建 Apple Silicon 安装包与增量补丁包（产物位于 dist/）
make dmg
```

## 许可证与第三方组件

- 应用源码基于 **[MIT License](./LICENSE)** 开源。
- 安装包内附带的独立可执行文件 `ffmpeg` / `ffprobe` 遵循 **GNU GPLv3**，详细声明与源码说明见 **[THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)**。
