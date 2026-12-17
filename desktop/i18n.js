"use strict";

/**
 * Bilingual localization (zh-CN / en-US) for LiveCut's native macOS desktop shell.
 */

const MESSAGES = {
  "zh-CN": {
    appMenu: {
      about: "关于 LiveCut",
      preferences: "设置...",
      services: "服务",
      hide: "隐藏 LiveCut",
      hideOthers: "隐藏其他",
      showAll: "全部显示",
      quit: "退出 LiveCut",
    },
    editMenu: {
      label: "编辑",
      undo: "撤销",
      redo: "重做",
      cut: "剪切",
      copy: "拷贝",
      paste: "粘贴",
      delete: "删除",
      selectAll: "全选",
    },
    viewMenu: {
      label: "显示",
      reload: "重新载入",
      forceReload: "强制重新载入",
      resetZoom: "实际大小",
      zoomIn: "放大",
      zoomOut: "缩小",
      toggleFullScreen: "进入全屏幕",
      toggleDevTools: "开发者工具",
    },
    windowMenu: {
      label: "窗口",
      minimize: "最小化",
      closeWindow: "隐藏窗口",
      bringAllToFront: "前置全部窗口",
    },
    tray: {
      statusIdle: "空闲 · 未在录制",
      statusRecording: "● 正在录制：{title}",
      defaultRoomTitle: "直播间",
      showWindow: "显示 LiveCut 窗口",
      openRecordings: "打开录像文件夹",
      openLogs: "打开日志文件夹",
      quit: "退出 LiveCut",
      tooltipIdle: "LiveCut — 空闲",
      tooltipRecording: "LiveCut — 正在录制 {duration}",
    },
    quitDialog: {
      title: "正在录制中",
      message: "LiveCut 正在录制「{title}」，退出会停止本场录制。确定要退出吗？",
      defaultRoomTitle: "当前直播间",
      continueButton: "继续录制",
      quitButton: "仍要退出",
    },
    startupError: {
      title: "LiveCut 后台服务启动失败",
      message: "本地核心服务未能在预期时间内就绪，请查看日志以排查原因。\n\n{detail}",
      openLogsButton: "打开日志文件夹",
      quitButton: "退出",
    },
  },
  "en-US": {
    appMenu: {
      about: "About LiveCut",
      preferences: "Settings...",
      services: "Services",
      hide: "Hide LiveCut",
      hideOthers: "Hide Others",
      showAll: "Show All",
      quit: "Quit LiveCut",
    },
    editMenu: {
      label: "Edit",
      undo: "Undo",
      redo: "Redo",
      cut: "Cut",
      copy: "Copy",
      paste: "Paste",
      delete: "Delete",
      selectAll: "Select All",
    },
    viewMenu: {
      label: "View",
      reload: "Reload",
      forceReload: "Force Reload",
      resetZoom: "Actual Size",
      zoomIn: "Zoom In",
      zoomOut: "Zoom Out",
      toggleFullScreen: "Toggle Full Screen",
      toggleDevTools: "Toggle Developer Tools",
    },
    windowMenu: {
      label: "Window",
      minimize: "Minimize",
      closeWindow: "Close Window",
      bringAllToFront: "Bring All to Front",
    },
    tray: {
      statusIdle: "Idle · Not recording",
      statusRecording: "● Recording: {title}",
      defaultRoomTitle: "Live Room",
      showWindow: "Show LiveCut Window",
      openRecordings: "Open Recordings Folder",
      openLogs: "Open Logs Folder",
      quit: "Quit LiveCut",
      tooltipIdle: "LiveCut — Idle",
      tooltipRecording: "LiveCut — Recording {duration}",
    },
    quitDialog: {
      title: "Recording in Progress",
      message:
        'LiveCut is currently recording "{title}". Quitting will stop this recording. Are you sure you want to quit?',
      defaultRoomTitle: "Current Live Room",
      continueButton: "Keep Recording",
      quitButton: "Quit Anyway",
    },
    startupError: {
      title: "LiveCut Backend Failed to Start",
      message:
        "The local LiveCut engine did not become ready in time. Please check the logs for details.\n\n{detail}",
      openLogsButton: "Open Logs Folder",
      quitButton: "Quit",
    },
  },
};

/**
 * Resolve requested language ("auto" | "zh-CN" | "en-US" | locale tags) to "zh-CN" or "en-US".
 *
 * @param {string | null | undefined} preferred
 * @param {string | null | undefined} systemLocale
 * @returns {"zh-CN" | "en-US"}
 */
function resolveLanguage(preferred, systemLocale) {
  const raw = String(preferred || "").trim().toLowerCase();
  if (raw && raw !== "auto") {
    if (raw.startsWith("zh")) {
      return "zh-CN";
    }
    if (raw.startsWith("en")) {
      return "en-US";
    }
  }
  const sys = String(systemLocale || "").trim().toLowerCase();
  return sys.startsWith("zh") ? "zh-CN" : "en-US";
}

/**
 * Return the localized dictionary for a resolved language.
 *
 * @param {string} lang
 */
function getMessages(lang) {
  return lang === "en-US" ? MESSAGES["en-US"] : MESSAGES["zh-CN"];
}

/**
 * Simple `{key}` template formatter.
 *
 * @param {string} template
 * @param {Record<string, string | number>} [params]
 * @returns {string}
 */
function formatMessage(template, params) {
  if (!params) {
    return template;
  }
  return template.replace(/\{(\w+)\}/g, (_match, key) =>
    Object.prototype.hasOwnProperty.call(params, key) ? String(params[key]) : `{${key}}`
  );
}

module.exports = {
  MESSAGES,
  resolveLanguage,
  getMessages,
  formatMessage,
};
