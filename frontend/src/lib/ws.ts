import { api } from "@/lib/api";
import { useRecorderStore } from "@/store/useRecorderStore";
import type {
  AsrModelStatus,
  BrowserInstallStatus,
  SessionMasterUpdatedEvent,
  SubtitleUpdatedEvent,
  UpdateInstallStatusModel,
  WsConsoleFrame,
} from "@/types/api";

export type MasterUpdatedListener = (ev: SessionMasterUpdatedEvent, ts: string) => void;
export type SubtitleUpdatedListener = (ev: SubtitleUpdatedEvent, ts: string) => void;
export type ModelDownloadUpdatedListener = (ev: AsrModelStatus, ts: string) => void;
export type BrowserInstallUpdatedListener = (ev: BrowserInstallStatus, ts: string) => void;
export type AppUpdateProgressListener = (ev: UpdateInstallStatusModel, ts: string) => void;

function buildWsUrl(path: string): string {
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${window.location.host}${path}`;
}

export function wsStreamUrl(): string {
  return buildWsUrl("/ws/stream");
}

export function wsConsoleUrl(): string {
  return buildWsUrl("/ws/console");
}

class ConsoleWsClient {
  private ws: WebSocket | null = null;
  private retry = 0;
  private pingTimer: number | null = null;
  private reconnectTimer: number | null = null;
  private stopped = false;
  private resyncing = false;
  private masterListeners = new Set<MasterUpdatedListener>();
  private subtitleListeners = new Set<SubtitleUpdatedListener>();
  private modelDownloadListeners = new Set<ModelDownloadUpdatedListener>();
  private browserInstallListeners = new Set<BrowserInstallUpdatedListener>();
  private appUpdateProgressListeners = new Set<AppUpdateProgressListener>();

  onMasterUpdated(listener: MasterUpdatedListener): () => void {
    this.masterListeners.add(listener);
    return () => {
      this.masterListeners.delete(listener);
    };
  }

  onSubtitleUpdated(listener: SubtitleUpdatedListener): () => void {
    this.subtitleListeners.add(listener);
    return () => {
      this.subtitleListeners.delete(listener);
    };
  }

  onModelDownloadUpdated(listener: ModelDownloadUpdatedListener): () => void {
    this.modelDownloadListeners.add(listener);
    return () => {
      this.modelDownloadListeners.delete(listener);
    };
  }

  onBrowserInstallUpdated(listener: BrowserInstallUpdatedListener): () => void {
    this.browserInstallListeners.add(listener);
    return () => {
      this.browserInstallListeners.delete(listener);
    };
  }

  onAppUpdateProgress(listener: AppUpdateProgressListener): () => void {
    this.appUpdateProgressListeners.add(listener);
    return () => {
      this.appUpdateProgressListeners.delete(listener);
    };
  }

  start(): void {
    this.stopped = false;
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    this.open();
  }

  stop(): void {
    this.stopped = true;
    this.clearTimers();
    if (this.ws) {
      const current = this.ws;
      this.ws = null;
      current.onclose = null;
      current.onerror = null;
      current.onmessage = null;
      current.onopen = null;
      current.close();
    }
    useRecorderStore.getState().setWsConnected(false);
  }

  private clearTimers(): void {
    if (this.pingTimer !== null) {
      window.clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private open(): void {
    if (this.stopped) return;
    const ws = new WebSocket(wsConsoleUrl());
    this.ws = ws;

    ws.onopen = () => {
      this.retry = 0;
      useRecorderStore.getState().setWsConnected(true);
      if (this.pingTimer !== null) window.clearInterval(this.pingTimer);
      this.pingTimer = window.setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "ping" }));
        }
      }, 15_000);
    };

    ws.onmessage = (event: MessageEvent<string>) => {
      let frame: WsConsoleFrame;
      try {
        frame = JSON.parse(String(event.data)) as WsConsoleFrame;
      } catch {
        return;
      }
      this.dispatch(frame);
    };

    ws.onerror = () => {
      // onclose will trigger exponential reconnect
    };

    ws.onclose = () => {
      useRecorderStore.getState().setWsConnected(false);
      if (this.pingTimer !== null) {
        window.clearInterval(this.pingTimer);
        this.pingTimer = null;
      }
      this.ws = null;
      if (this.stopped) return;
      const delayMs = Math.min(30_000, 500 * 2 ** this.retry);
      this.retry += 1;
      this.reconnectTimer = window.setTimeout(() => {
        this.reconnectTimer = null;
        this.open();
      }, delayMs);
    };
  }

  private dispatch(frame: WsConsoleFrame): void {
    const store = useRecorderStore.getState();

    if (frame.type === "pong") {
      return;
    }

    if (frame.type === "init_snapshot") {
      store.applySnapshot(frame.data, frame.seq);
      return;
    }

    if (frame.seq <= store.lastSeq) {
      return;
    }

    if (store.lastSeq > 0 && frame.seq > store.lastSeq + 1) {
      void this.resyncSnapshot(frame.seq);
    }

    switch (frame.type) {
      case "session_state":
        store.applySessionState(frame.data, frame.seq);
        break;
      case "record_tick":
        store.applyRecordTick(frame.data, frame.seq);
        break;
      case "mark_added":
        store.applyMarkAdded(frame.data, frame.seq);
        break;
      case "mark_removed":
        store.applyMarkRemoved(frame.data, frame.seq);
        break;
      case "clip_updated":
        store.applyClipUpdated(frame.data, frame.seq);
        break;
      case "session_master_updated":
        store.applyMasterUpdated(frame.data, frame.ts, frame.seq);
        for (const listener of this.masterListeners) {
          listener(frame.data, frame.ts);
        }
        break;
      case "subtitle_updated":
        store.applySubtitleUpdated(frame.data, frame.ts, frame.seq);
        for (const listener of this.subtitleListeners) {
          listener(frame.data, frame.ts);
        }
        break;
      case "model_download_updated":
        useRecorderStore.setState((state) => ({
          lastSeq: Math.max(state.lastSeq, frame.seq),
        }));
        for (const listener of this.modelDownloadListeners) {
          listener(frame.data, frame.ts);
        }
        break;
      case "browser_install_updated":
        useRecorderStore.setState((state) => ({
          lastSeq: Math.max(state.lastSeq, frame.seq),
        }));
        for (const listener of this.browserInstallListeners) {
          listener(frame.data, frame.ts);
        }
        break;
      case "app_update_progress":
        useRecorderStore.setState((state) => ({
          lastSeq: Math.max(state.lastSeq, frame.seq),
        }));
        for (const listener of this.appUpdateProgressListeners) {
          listener(frame.data, frame.ts);
        }
        break;
      case "alert":
        store.applyAlert(frame.data, frame.ts, frame.seq);
        break;
      default:
        break;
    }
  }

  async resyncSnapshot(latestSeq?: number): Promise<void> {
    if (this.resyncing) return;
    this.resyncing = true;
    try {
      const snapshot = await api.session.snapshot();
      useRecorderStore.getState().applySnapshot(snapshot, latestSeq);
    } catch {
      // ignore transient resync failure
    } finally {
      this.resyncing = false;
    }
  }
}

export const consoleWs = new ConsoleWsClient();
