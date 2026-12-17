"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("livecutDesktop", {
  isElectron: true,
  platform: process.platform,
  setLanguage: (lang) => {
    if (typeof lang === "string") {
      ipcRenderer.send("livecut:set-language", lang);
    }
  },
  hideWindow: () => {
    ipcRenderer.send("livecut:hide-window");
  },
  openExternal: (url) => ipcRenderer.invoke("livecut:open-external", url),
});
