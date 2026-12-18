"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("livecutDesktop", {
  isElectron: true,
  platform: process.platform,
  hasCustomTitlebar: process.platform === "darwin",
  setLanguage: (lang) => {
    if (typeof lang === "string") {
      ipcRenderer.send("livecut:set-language", lang);
    }
  },
  hideWindow: () => {
    ipcRenderer.send("livecut:hide-window");
  },
  openExternal: (url) => ipcRenderer.invoke("livecut:open-external", url),
  isFullScreen: () => ipcRenderer.invoke("livecut:get-fullscreen"),
  onFullScreenChange: (callback) => {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, isFull) => callback(Boolean(isFull));
    ipcRenderer.on("livecut:fullscreen-change", listener);
    return () => ipcRenderer.removeListener("livecut:fullscreen-change", listener);
  },
});
