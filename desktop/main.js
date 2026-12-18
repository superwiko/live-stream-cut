"use strict";

const {
  app,
  BrowserWindow,
  Menu,
  Tray,
  dialog,
  ipcMain,
  nativeImage,
  shell,
} = require("electron");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const os = require("node:os");
const path = require("node:path");

const { resolveLanguage, getMessages, formatMessage } = require("./i18n");

// Ensure loopback traffic never detours through a system HTTP/SOCKS proxy.
app.commandLine.appendSwitch("proxy-bypass-list", "127.0.0.1;localhost");
app.setName("LiveCut");

// ---------------------------------------------------------------------------
// Configuration & Path Helpers
// ---------------------------------------------------------------------------

function expandHomeDir(rawPath) {
  const trimmed = String(rawPath || "").trim();
  if (!trimmed) {
    return path.join(os.homedir(), ".live-stream-cut");
  }
  if (trimmed === "~") {
    return os.homedir();
  }
  if (trimmed.startsWith("~/")) {
    return path.join(os.homedir(), trimmed.slice(2));
  }
  return trimmed;
}

function parsePort(raw, fallback) {
  const n = Number.parseInt(String(raw || "").trim(), 10);
  return Number.isInteger(n) && n >= 1 && n <= 65535 ? n : fallback;
}

function normalizeUrlBase(raw) {
  return String(raw || "")
    .trim()
    .replace(/\/+$/, "");
}

function buildRuntimeConfig() {
  const isPackaged = app.isPackaged;
  const host = "127.0.0.1";
  const devUiUrl = !isPackaged ? normalizeUrlBase(process.env.LIVE_CUT_DEV_URL) : "";
  const devApiUrl = !isPackaged ? normalizeUrlBase(process.env.LIVE_CUT_API_URL) : "";

  const defaultPort = devUiUrl ? 8791 : 8790;
  const port = parsePort(process.env.LIVE_CUT_PORT, defaultPort);

  const apiBase = devApiUrl || (devUiUrl ? `http://${host}:8791` : `http://${host}:${port}`);
  const uiBase = devUiUrl || apiBase;
  const dataRoot = path.resolve(expandHomeDir(process.env.LIVE_CUT_DATA_DIR));
  const logsDir = path.join(dataRoot, "logs");

  return {
    isPackaged,
    host,
    port,
    devUiUrl,
    apiBase,
    uiBase,
    dataRoot,
    logsDir,
  };
}

// ---------------------------------------------------------------------------
// Direct Loopback HTTP Helpers (explicitly bypasses any system proxy)
// ---------------------------------------------------------------------------

function localHttpRequest(method, urlStr, options = {}) {
  const timeoutMs = typeof options.timeoutMs === "number" ? options.timeoutMs : 800;
  const jsonBody = options.body !== undefined ? JSON.stringify(options.body) : null;

  return new Promise((resolve) => {
    let parsed;
    try {
      parsed = new URL(urlStr);
    } catch {
      resolve({ ok: false, status: 0, data: null });
      return;
    }

    const transport = parsed.protocol === "https:" ? https : http;
    const headers = {
      Accept: "application/json",
    };
    if (jsonBody !== null) {
      headers["Content-Type"] = "application/json";
      headers["Content-Length"] = Buffer.byteLength(jsonBody);
    }

    let settled = false;
    const finish = (result) => {
      if (!settled) {
        settled = true;
        resolve(result);
      }
    };

    const req = transport.request(
      {
        protocol: parsed.protocol,
        hostname: parsed.hostname,
        port: parsed.port || (parsed.protocol === "https:" ? 443 : 80),
        path: `${parsed.pathname}${parsed.search}`,
        method,
        headers,
        timeout: timeoutMs,
      },
      (res) => {
        const chunks = [];
        res.on("data", (chunk) => chunks.push(chunk));
        res.on("end", () => {
          const text = Buffer.concat(chunks).toString("utf8");
          let data = null;
          if (text) {
            try {
              data = JSON.parse(text);
            } catch {
              data = text;
            }
          }
          const status = res.statusCode || 0;
          finish({ ok: status >= 200 && status < 300, status, data });
        });
      }
    );

    req.on("timeout", () => {
      req.destroy();
      finish({ ok: false, status: 0, data: null });
    });

    req.on("error", () => {
      finish({ ok: false, status: 0, data: null });
    });

    if (jsonBody !== null) {
      req.write(jsonBody);
    }
    req.end();
  });
}

async function checkBackendHealth(apiBase, timeoutMs = 800) {
  const res = await localHttpRequest("GET", `${apiBase}/api/health`, { timeoutMs });
  return Boolean(res.ok && res.data && typeof res.data === "object" && res.data.status === "ok");
}

async function checkUrlReachable(urlStr, timeoutMs = 800) {
  const res = await localHttpRequest("GET", urlStr, { timeoutMs });
  return res.status > 0 && res.status < 500;
}

function validateExternalHttpUrl(rawUrl) {
  if (typeof rawUrl !== "string") {
    return null;
  }
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.toString();
    }
  } catch {
    return null;
  }
  return null;
}

function formatDuration(elapsedMs) {
  const totalSec = Math.max(0, Math.floor(Number(elapsedMs || 0) / 1000));
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const seconds = totalSec % 60;
  return [hours, minutes, seconds].map((n) => String(n).padStart(2, "0")).join(":");
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// ---------------------------------------------------------------------------
// Application State
// ---------------------------------------------------------------------------

const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) {
  app.exit(0);
}

let runtimeCfg = null;
let mainWindow = null;
let tray = null;
let hasTrayIcon = false;

let sidecarProc = null;
let sidecarOwned = false;
let sidecarStopped = false;
let sidecarExitInfo = null;
let sidecarLogStream = null;
let shutdownPromise = null;

let backendReady = false;
let uiLoaded = false;
let isQuitting = false;
let quitDialogOpen = false;

let currentLangPreference = "auto";
let currentLang = "zh-CN";
let currentRecordState = "stopped";
let currentRoomTitle = "";
let currentElapsedMs = 0;

let lastTrayTitle = null;
let lastTrayMenuKey = null;
let pollTimer = null;
let pollInFlight = false;

// ---------------------------------------------------------------------------
// Logging
// ---------------------------------------------------------------------------

function openSidecarLogStream(logsDir) {
  try {
    fs.mkdirSync(logsDir, { recursive: true });
    const logPath = path.join(logsDir, "desktop_sidecar.log");
    const stream = fs.createWriteStream(logPath, { flags: "a" });
    stream.on("error", () => {
      // Never crash Electron if log file becomes unwritable.
    });
    stream.write(
      `\n=== LiveCut sidecar launch ${new Date().toISOString()} (hostPid=${process.pid}) ===\n`
    );
    return stream;
  } catch {
    return null;
  }
}

function logSidecarLine(line) {
  if (!sidecarLogStream) {
    return;
  }
  try {
    sidecarLogStream.write(`[desktop] ${new Date().toISOString()} ${line}\n`);
  } catch {
    // ignore log write failures
  }
}

function closeSidecarLogStream() {
  if (!sidecarLogStream) {
    return;
  }
  const stream = sidecarLogStream;
  sidecarLogStream = null;
  try {
    stream.end();
  } catch {
    // ignore
  }
}

// ---------------------------------------------------------------------------
// Sidecar Lifecycle
// ---------------------------------------------------------------------------

function resolveSidecarCommand(cfg) {
  if (cfg.isPackaged) {
    const binPath = path.join(process.resourcesPath, "backend", "LiveCutBackend");
    return {
      command: binPath,
      args: [],
      cwd: path.dirname(binPath),
    };
  }

  // Dev mode without external Vite/API servers: try spawning local venv backend directly.
  const repoRoot = path.resolve(__dirname, "..");
  const venvPython = path.join(repoRoot, "backend", ".venv", "bin", "python");
  const entryScript = path.join(repoRoot, "backend", "desktop_entry.py");
  if (fs.existsSync(venvPython) && fs.existsSync(entryScript)) {
    return {
      command: venvPython,
      args: [entryScript],
      cwd: path.join(repoRoot, "backend"),
    };
  }
  return null;
}

function spawnBackendSidecar(cfg) {
  const spec = resolveSidecarCommand(cfg);
  if (!spec) {
    return false;
  }
  if (cfg.isPackaged && !fs.existsSync(spec.command)) {
    sidecarExitInfo = {
      code: -1,
      signal: null,
      error: `Backend binary not found at ${spec.command}`,
    };
    return false;
  }

  sidecarLogStream = openSidecarLogStream(cfg.logsDir);

  const env = {
    ...process.env,
    LIVE_CUT_NO_GUI: "1",
    LIVE_CUT_HOST: cfg.host,
    LIVE_CUT_PORT: String(cfg.port),
    LIVE_CUT_HOST_PID: String(process.pid),
    LIVE_CUT_DATA_DIR: cfg.dataRoot,
    LIVE_CUT_UPDATE_REPO: process.env.LIVE_CUT_UPDATE_REPO || "superwiko/live-stream-cut",
    HF_HUB_DISABLE_XET: "1",
  };
  // Scrub overlay/bundle env vars that macOS `open` may inherit from an older updater process.
  delete env.LIVE_CUT_OVERLAY_VERSION;
  delete env.LIVE_CUT_OVERLAY_DIR;
  if (cfg.isPackaged) {
    delete env.LIVE_CUT_FRONTEND_DIST;
    delete env.LIVE_CUT_BUNDLED_BIN_DIR;
  }

  logSidecarLine(`Spawning backend: ${spec.command} ${spec.args.join(" ")}`.trim());

  const child = spawn(spec.command, spec.args, {
    cwd: spec.cwd,
    env,
    stdio: ["ignore", "pipe", "pipe"],
  });

  sidecarProc = child;
  sidecarOwned = true;
  sidecarStopped = false;
  sidecarExitInfo = null;

  if (child.stdout && sidecarLogStream) {
    child.stdout.pipe(sidecarLogStream, { end: false });
  }
  if (child.stderr && sidecarLogStream) {
    child.stderr.pipe(sidecarLogStream, { end: false });
  }

  child.on("error", (err) => {
    sidecarExitInfo = { code: -1, signal: null, error: err.message };
    logSidecarLine(`Sidecar spawn error: ${err.message}`);
  });

  child.on("exit", (code, sig) => {
    logSidecarLine(`Sidecar exited (code=${code}, signal=${sig})`);
    sidecarExitInfo = { code, signal: sig, error: null };
    sidecarProc = null;
    sidecarStopped = true;

    // If the sidecar exited cleanly on its own after startup (e.g. backend self-updater
    // requested shutdown via request_app_quit), exit Electron cleanly so relaunch helpers proceed.
    if (sidecarOwned && backendReady && !isQuitting && code === 0 && !sig) {
      logSidecarLine("Sidecar exited cleanly (code=0); shutting down desktop shell");
      void finalizeQuit();
    }
  });

  return true;
}

function stopSidecarCleanly(timeoutMs = 4000) {
  if (shutdownPromise) {
    return shutdownPromise;
  }

  const proc = sidecarProc;
  if (!sidecarOwned || !proc || proc.exitCode !== null) {
    sidecarStopped = true;
    closeSidecarLogStream();
    shutdownPromise = Promise.resolve();
    return shutdownPromise;
  }

  shutdownPromise = new Promise((resolve) => {
    let settled = false;
    let killTimer = null;
    let hardFallbackTimer = null;

    const done = () => {
      if (settled) {
        return;
      }
      settled = true;
      if (killTimer) clearTimeout(killTimer);
      if (hardFallbackTimer) clearTimeout(hardFallbackTimer);
      sidecarStopped = true;
      sidecarProc = null;
      closeSidecarLogStream();
      resolve();
    };

    proc.once("exit", done);

    try {
      logSidecarLine("Sending SIGTERM to sidecar");
      proc.kill("SIGTERM");
    } catch {
      done();
      return;
    }

    killTimer = setTimeout(() => {
      if (settled) {
        return;
      }
      try {
        logSidecarLine(`Sidecar did not exit within ${timeoutMs}ms; sending SIGKILL`);
        proc.kill("SIGKILL");
      } catch {
        done();
        return;
      }
      hardFallbackTimer = setTimeout(done, 400);
    }, timeoutMs);
  });

  return shutdownPromise;
}

async function waitForBackendAndUi(cfg, timeoutMs = 35000) {
  const deadline = Date.now() + timeoutMs;
  const needSeparateUiCheck = cfg.uiBase !== cfg.apiBase;

  while (Date.now() < deadline) {
    if (isQuitting) {
      return false;
    }
    if (sidecarOwned && sidecarExitInfo !== null) {
      return false;
    }
    const apiHealthy = await checkBackendHealth(cfg.apiBase, 800);
    if (apiHealthy) {
      if (!needSeparateUiCheck) {
        return true;
      }
      const uiReachable = await checkUrlReachable(cfg.uiBase, 800);
      if (uiReachable) {
        return true;
      }
    }
    await sleep(150);
  }
  return checkBackendHealth(cfg.apiBase, 800);
}

// ---------------------------------------------------------------------------
// Localization & Native Menus / Tray
// ---------------------------------------------------------------------------

function applyLanguage(preferred) {
  currentLangPreference = preferred || "auto";
  const resolved = resolveLanguage(currentLangPreference, app.getLocale());
  const changed = resolved !== currentLang;
  currentLang = resolved;

  rebuildApplicationMenu();
  if (changed || lastTrayMenuKey === null) {
    updateTrayPresentation({ forceMenu: true });
  }
}

function showMainWindow() {
  if (isQuitting) {
    return;
  }
  if (!mainWindow || mainWindow.isDestroyed()) {
    createMainWindow();
    if (backendReady && runtimeCfg) {
      loadAppUrl();
    }
  }
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  if (mainWindow.isMinimized()) {
    mainWindow.restore();
  }
  mainWindow.show();
  mainWindow.focus();
  if (process.platform === "darwin") {
    app.focus({ steal: true });
  }
}

function hideMainWindow() {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.hide();
  }
}

function openPreferencesInWindow() {
  showMainWindow();
  if (mainWindow && !mainWindow.isDestroyed() && uiLoaded) {
    // Dispatch native Cmd+, keydown so the React shell switches straight to the Settings tab.
    mainWindow.webContents
      .executeJavaScript(
        'window.dispatchEvent(new KeyboardEvent("keydown", { key: ",", metaKey: true, bubbles: true, cancelable: true }));',
        true
      )
      .catch(() => undefined);
  }
}

async function openRecordingsFolder() {
  if (!runtimeCfg) {
    return;
  }
  const res = await localHttpRequest("POST", `${runtimeCfg.apiBase}/api/settings/open-recordings-dir`, {
    timeoutMs: 3000,
  });
  if (res.ok) {
    return;
  }

  // Fallback if backend route is momentarily unavailable: query settings or default path.
  let targetDir = path.join(runtimeCfg.dataRoot, "recordings");
  const settingsRes = await localHttpRequest("GET", `${runtimeCfg.apiBase}/api/settings`, {
    timeoutMs: 1200,
  });
  if (settingsRes.ok && settingsRes.data && typeof settingsRes.data === "object") {
    const configured = String(
      settingsRes.data.recordings_dir || settingsRes.data.default_recordings_dir || ""
    ).trim();
    if (configured) {
      targetDir = path.resolve(expandHomeDir(configured));
    }
  }
  try {
    fs.mkdirSync(targetDir, { recursive: true });
  } catch {
    // ignore mkdir error and still try opening
  }
  await shell.openPath(targetDir);
}

async function openLogsFolder() {
  if (!runtimeCfg) {
    return;
  }
  try {
    fs.mkdirSync(runtimeCfg.logsDir, { recursive: true });
  } catch {
    // ignore
  }
  await shell.openPath(runtimeCfg.logsDir);
}

function rebuildApplicationMenu() {
  const msg = getMessages(currentLang);
  const isMac = process.platform === "darwin";

  const template = [
    ...(isMac
      ? [
          {
            label: "LiveCut",
            submenu: [
              { role: "about", label: msg.appMenu.about },
              { type: "separator" },
              {
                label: msg.appMenu.preferences,
                accelerator: "CommandOrControl+,",
                click: () => openPreferencesInWindow(),
              },
              { type: "separator" },
              { role: "services", label: msg.appMenu.services },
              { type: "separator" },
              { role: "hide", label: msg.appMenu.hide },
              { role: "hideOthers", label: msg.appMenu.hideOthers },
              { role: "unhide", label: msg.appMenu.showAll },
              { type: "separator" },
              {
                label: msg.appMenu.quit,
                accelerator: "CommandOrControl+Q",
                click: () => app.quit(),
              },
            ],
          },
        ]
      : []),
    {
      label: msg.editMenu.label,
      submenu: [
        { role: "undo", label: msg.editMenu.undo },
        { role: "redo", label: msg.editMenu.redo },
        { type: "separator" },
        { role: "cut", label: msg.editMenu.cut },
        { role: "copy", label: msg.editMenu.copy },
        { role: "paste", label: msg.editMenu.paste },
        { role: "delete", label: msg.editMenu.delete },
        { type: "separator" },
        { role: "selectAll", label: msg.editMenu.selectAll },
      ],
    },
    {
      label: msg.viewMenu.label,
      submenu: [
        { role: "reload", label: msg.viewMenu.reload },
        { role: "forceReload", label: msg.viewMenu.forceReload },
        { type: "separator" },
        { role: "resetZoom", label: msg.viewMenu.resetZoom },
        { role: "zoomIn", label: msg.viewMenu.zoomIn },
        { role: "zoomOut", label: msg.viewMenu.zoomOut },
        { type: "separator" },
        { role: "togglefullscreen", label: msg.viewMenu.toggleFullScreen },
        { type: "separator" },
        { role: "toggleDevTools", label: msg.viewMenu.toggleDevTools },
      ],
    },
    {
      label: msg.windowMenu.label,
      submenu: [
        { role: "minimize", label: msg.windowMenu.minimize },
        {
          label: msg.windowMenu.closeWindow,
          accelerator: "CommandOrControl+W",
          click: () => hideMainWindow(),
        },
        ...(isMac
          ? [
              { type: "separator" },
              { role: "front", label: msg.windowMenu.bringAllToFront },
            ]
          : []),
      ],
    },
  ];

  const menu = Menu.buildFromTemplate(template);
  Menu.setApplicationMenu(menu);
}

function createTray() {
  if (tray) {
    return;
  }

  const iconPath = path.join(__dirname, "assets", "trayTemplate.png");
  let icon = nativeImage.createEmpty();
  if (fs.existsSync(iconPath)) {
    const loaded = nativeImage.createFromPath(iconPath);
    if (!loaded.isEmpty()) {
      loaded.setTemplateImage(true);
      icon = loaded;
      hasTrayIcon = true;
    }
  }

  tray = new Tray(icon);
  tray.setToolTip("LiveCut");
  updateTrayPresentation({ forceMenu: true });
}

function updateTrayPresentation(options = {}) {
  if (!tray || tray.isDestroyed()) {
    return;
  }

  const forceMenu = Boolean(options.forceMenu);
  const msg = getMessages(currentLang);
  const isRecording = currentRecordState === "recording";
  const duration = formatDuration(currentElapsedMs);

  let nextTitle;
  let statusLabel;
  let tooltip;

  if (isRecording) {
    nextTitle = hasTrayIcon ? ` ● ${duration}` : `LiveCut ● ${duration}`;
    const roomLabel = currentRoomTitle || msg.tray.defaultRoomTitle;
    statusLabel = formatMessage(msg.tray.statusRecording, { title: roomLabel });
    tooltip = formatMessage(msg.tray.tooltipRecording, { duration });
  } else {
    nextTitle = hasTrayIcon ? "" : "LiveCut";
    statusLabel = msg.tray.statusIdle;
    tooltip = msg.tray.tooltipIdle;
  }

  if (nextTitle !== lastTrayTitle) {
    lastTrayTitle = nextTitle;
    tray.setTitle(nextTitle);
    tray.setToolTip(tooltip);
  }

  const menuKey = `${currentLang}|${statusLabel}`;
  if (forceMenu || menuKey !== lastTrayMenuKey) {
    lastTrayMenuKey = menuKey;
    const contextMenu = Menu.buildFromTemplate([
      { label: statusLabel, enabled: false },
      { type: "separator" },
      { label: msg.tray.showWindow, click: () => showMainWindow() },
      { label: msg.tray.openRecordings, click: () => void openRecordingsFolder() },
      { label: msg.tray.openLogs, click: () => void openLogsFolder() },
      { type: "separator" },
      { label: msg.tray.quit, click: () => app.quit() },
    ]);
    tray.setContextMenu(contextMenu);
  }
}

async function syncInitialSettingsLanguage(cfg) {
  const res = await localHttpRequest("GET", `${cfg.apiBase}/api/settings`, { timeoutMs: 1500 });
  if (res.ok && res.data && typeof res.data === "object" && typeof res.data.ui_language === "string") {
    applyLanguage(res.data.ui_language);
  }
}

async function pollRecordingSnapshot() {
  if (pollInFlight || isQuitting || !runtimeCfg) {
    return;
  }
  pollInFlight = true;
  try {
    const res = await localHttpRequest("GET", `${runtimeCfg.apiBase}/api/session/snapshot`, {
      timeoutMs: 800,
    });
    if (res.ok && res.data && typeof res.data === "object") {
      currentRecordState = String(res.data.record_state || "stopped");
      currentElapsedMs = Number(res.data.elapsed_ms || 0);
      currentRoomTitle = String(res.data.room_title || res.data.room_id || "").trim();
      updateTrayPresentation();
    }
  } finally {
    pollInFlight = false;
  }
}

function startStatusPolling() {
  if (pollTimer) {
    return;
  }
  void pollRecordingSnapshot();
  pollTimer = setInterval(() => {
    void pollRecordingSnapshot();
  }, 1000);
}

function stopStatusPolling() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

// ---------------------------------------------------------------------------
// Main Window
// ---------------------------------------------------------------------------

function createMainWindow() {
  const isMac = process.platform === "darwin";
  const win = new BrowserWindow({
    width: 1360,
    height: 860,
    minWidth: 1024,
    minHeight: 680,
    title: "LiveCut",
    backgroundColor: "#ffffff",
    ...(isMac
      ? {
          titleBarStyle: "hiddenInset",
          trafficLightPosition: { x: 14, y: 13 },
        }
      : {}),
    show: true,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      backgroundThrottling: false,
    },
  });

  uiLoaded = false;

  if (isMac) {
    win.on("enter-full-screen", () => {
      if (!win.isDestroyed()) {
        win.webContents.send("livecut:fullscreen-change", true);
      }
    });
    win.on("leave-full-screen", () => {
      if (!win.isDestroyed()) {
        win.webContents.send("livecut:fullscreen-change", false);
      }
    });
  }

  win.webContents.setWindowOpenHandler(({ url }) => {
    const safeUrl = validateExternalHttpUrl(url);
    if (safeUrl) {
      void shell.openExternal(safeUrl);
    }
    return { action: "deny" };
  });

  win.webContents.on("will-navigate", (event, targetUrl) => {
    if (!runtimeCfg) {
      return;
    }
    let isInternal = false;
    try {
      const target = new URL(targetUrl);
      if (target.protocol === "file:") {
        isInternal = true;
      } else {
        const uiOrigin = new URL(runtimeCfg.uiBase).origin;
        const apiOrigin = new URL(runtimeCfg.apiBase).origin;
        isInternal = target.origin === uiOrigin || target.origin === apiOrigin;
      }
    } catch {
      isInternal = false;
    }
    if (!isInternal) {
      event.preventDefault();
      const safeUrl = validateExternalHttpUrl(targetUrl);
      if (safeUrl) {
        void shell.openExternal(safeUrl);
      }
    }
  });

  win.on("close", (event) => {
    if (!isQuitting) {
      event.preventDefault();
      win.hide();
    }
  });

  win.on("closed", () => {
    if (mainWindow === win) {
      mainWindow = null;
      uiLoaded = false;
    }
  });

  mainWindow = win;
  void win.loadFile(path.join(__dirname, "splash.html"));
  return win;
}

function loadAppUrl() {
  if (!mainWindow || mainWindow.isDestroyed() || !runtimeCfg) {
    return;
  }
  const targetUrl = runtimeCfg.uiBase;
  mainWindow.webContents.once("did-finish-load", () => {
    uiLoaded = true;
  });
  void mainWindow.loadURL(targetUrl);
}

// ---------------------------------------------------------------------------
// Safe Quit & Self-Update Shutdown
// ---------------------------------------------------------------------------

async function finalizeQuit() {
  isQuitting = true;
  stopStatusPolling();

  if (tray && !tray.isDestroyed()) {
    try {
      tray.destroy();
    } catch {
      // ignore
    }
    tray = null;
  }

  if (mainWindow && !mainWindow.isDestroyed()) {
    try {
      mainWindow.hide();
    } catch {
      // ignore
    }
  }

  await stopSidecarCleanly(4000);
  app.exit(0);
}

function isRecordingActive() {
  return currentRecordState === "recording" || currentRecordState === "stopping";
}

function handleProcessTerminationSignal(sigName) {
  logSidecarLine(`Received ${sigName}; shutting down immediately without confirmation`);
  isQuitting = true;
  void finalizeQuit();
}

process.on("SIGTERM", () => handleProcessTerminationSignal("SIGTERM"));
process.on("SIGINT", () => handleProcessTerminationSignal("SIGINT"));

// ---------------------------------------------------------------------------
// IPC Handlers
// ---------------------------------------------------------------------------

function registerIpcHandlers() {
  ipcMain.on("livecut:hide-window", () => {
    hideMainWindow();
  });

  ipcMain.on("livecut:set-language", (_event, lang) => {
    if (typeof lang === "string") {
      applyLanguage(lang);
    }
  });

  ipcMain.handle("livecut:open-external", async (_event, rawUrl) => {
    const safeUrl = validateExternalHttpUrl(rawUrl);
    if (!safeUrl) {
      return false;
    }
    await shell.openExternal(safeUrl);
    return true;
  });

  ipcMain.handle("livecut:get-fullscreen", () => {
    return Boolean(mainWindow && !mainWindow.isDestroyed() && mainWindow.isFullScreen());
  });
}

// ---------------------------------------------------------------------------
// App Lifecycle
// ---------------------------------------------------------------------------

if (gotSingleInstanceLock) {
  app.on("second-instance", () => {
    showMainWindow();
  });

  app.on("activate", () => {
    showMainWindow();
  });

  app.on("window-all-closed", () => {
    // Keep LiveCut alive in the macOS menu bar while recording or idle.
  });

  app.on("before-quit", (event) => {
    if (isQuitting && sidecarStopped) {
      return;
    }

    if (!isQuitting && isRecordingActive()) {
      event.preventDefault();
      if (quitDialogOpen) {
        return;
      }
      quitDialogOpen = true;
      showMainWindow();

      const msg = getMessages(currentLang);
      const roomLabel = currentRoomTitle || msg.quitDialog.defaultRoomTitle;
      const parentWin = mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined;

      void dialog
        .showMessageBox(parentWin, {
          type: "warning",
          title: msg.quitDialog.title,
          message: msg.quitDialog.title,
          detail: formatMessage(msg.quitDialog.message, { title: roomLabel }),
          buttons: [msg.quitDialog.continueButton, msg.quitDialog.quitButton],
          defaultId: 0,
          cancelId: 0,
          noLink: true,
        })
        .then(({ response }) => {
          quitDialogOpen = false;
          if (response === 1) {
            void finalizeQuit();
          }
        })
        .catch(() => {
          quitDialogOpen = false;
        });
      return;
    }

    event.preventDefault();
    void finalizeQuit();
  });

  app.whenReady().then(async () => {
    runtimeCfg = buildRuntimeConfig();
    registerIpcHandlers();

    currentLang = resolveLanguage("auto", app.getLocale());
    rebuildApplicationMenu();
    createTray();
    createMainWindow();

    // Reuse an already-healthy backend (e.g. dev mode or existing instance), otherwise spawn sidecar.
    const alreadyRunning = await checkBackendHealth(runtimeCfg.apiBase, 800);
    if (!alreadyRunning && (runtimeCfg.isPackaged || !runtimeCfg.devUiUrl)) {
      spawnBackendSidecar(runtimeCfg);
    }

    const ready = await waitForBackendAndUi(runtimeCfg, 35000);
    if (isQuitting) {
      return;
    }

    if (!ready) {
      const msg = getMessages(currentLang);
      const detail =
        (sidecarExitInfo &&
          (sidecarExitInfo.error ||
            `exit code=${sidecarExitInfo.code}, signal=${sidecarExitInfo.signal}`)) ||
        `Health check timed out at ${runtimeCfg.apiBase}/api/health`;
      const parentWin = mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined;
      const res = await dialog.showMessageBox(parentWin, {
        type: "error",
        title: msg.startupError.title,
        message: msg.startupError.title,
        detail: formatMessage(msg.startupError.message, { detail }),
        buttons: [msg.startupError.openLogsButton, msg.startupError.quitButton],
        defaultId: 0,
        cancelId: 1,
        noLink: true,
      });
      if (res.response === 0) {
        await openLogsFolder();
      }
      await finalizeQuit();
      return;
    }

    backendReady = true;
    loadAppUrl();
    void syncInitialSettingsLanguage(runtimeCfg);
    startStatusPolling();
  });
}
