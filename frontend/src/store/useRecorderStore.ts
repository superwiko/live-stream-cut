import { create } from "zustand";

import type {
  AlertEvent,
  Clip,
  ClipUpdatedEvent,
  ConnectionState,
  Gap,
  Mark,
  MarkAddedEvent,
  MarkRemovedEvent,
  RecordState,
  RecordTickEvent,
  RunMode,
  SessionMasterUpdatedEvent,
  SessionSnapshot,
  SessionStateEvent,
  StreamMeta,
  SubtitleUpdatedEvent,
} from "@/types/api";

export interface RecorderAlert extends AlertEvent {
  ts: string;
}

export interface RecorderMasterEvent extends SessionMasterUpdatedEvent {
  ts: string;
}

export interface RecorderStoreState {
  wsConnected: boolean;
  hydrated: boolean;
  lastSeq: number;

  mode: RunMode;
  connection_state: ConnectionState;
  record_state: RecordState;
  platform: string;
  room_id: string | null;
  room_ref: string | null;
  room_title: string;
  stream: StreamMeta | null;
  session_id: string | null;

  elapsed_ms: number;
  cursor_ms: number;
  current_segment_ms: number;
  bitrate_bps: number;
  disk_free_gb: number;
  disk_warning: boolean;
  disk_warn_gb: number;

  marks: Mark[];
  gaps: Gap[];
  clips: Clip[];
  last_error: string | null;
  alerts: RecorderAlert[];
  lastMasterEvent: RecorderMasterEvent | null;

  setWsConnected: (connected: boolean) => void;
  setDiskWarnGb: (warnGb: number) => void;
  applySnapshot: (snapshot: SessionSnapshot, seq?: number) => void;
  applySessionState: (ev: SessionStateEvent, seq?: number) => void;
  applyRecordTick: (ev: RecordTickEvent, seq?: number) => void;
  applyMarkAdded: (ev: MarkAddedEvent, seq?: number) => void;
  applyMarkRemoved: (ev: MarkRemovedEvent, seq?: number) => void;
  upsertMarkLocal: (mark: Mark) => void;
  removeMarkLocal: (markId: string) => void;
  applyClipUpdated: (ev: ClipUpdatedEvent, seq?: number) => void;
  applyMasterUpdated: (ev: SessionMasterUpdatedEvent, ts: string, seq?: number) => void;
  applySubtitleUpdated: (ev: SubtitleUpdatedEvent, ts: string, seq?: number) => void;
  upsertClipLocal: (clip: Clip) => void;
  removeClip: (clipId: string) => void;
  applyAlert: (ev: AlertEvent, ts: string, seq?: number) => void;
  dismissAlert: (id: string) => void;
}

function upsertClip(list: Clip[], next: Clip): Clip[] {
  const idx = list.findIndex((c) => c.id === next.id);
  if (idx === -1) {
    return [next, ...list].sort((a, b) => b.seq_no - a.seq_no);
  }
  const copy = [...list];
  copy[idx] = next;
  return copy;
}

function upsertMark(list: Mark[], next: Mark): Mark[] {
  const idx = list.findIndex((m) => m.id === next.id);
  const updated =
    idx === -1 ? [...list, next] : list.map((m, i) => (i === idx ? next : m));
  return updated.sort((a, b) => a.ts_ms - b.ts_ms);
}

export const useRecorderStore = create<RecorderStoreState>((set) => ({
  wsConnected: false,
  hydrated: false,
  lastSeq: 0,

  mode: "real",
  connection_state: "idle",
  record_state: "stopped",
  platform: "douyin",
  room_id: null,
  room_ref: null,
  room_title: "",
  stream: null,
  session_id: null,

  elapsed_ms: 0,
  cursor_ms: 0,
  current_segment_ms: 0,
  bitrate_bps: 0,
  disk_free_gb: 0,
  disk_warning: false,
  disk_warn_gb: 5.0,

  marks: [],
  gaps: [],
  clips: [],
  last_error: null,
  alerts: [],
  lastMasterEvent: null,

  setWsConnected: (wsConnected) => set({ wsConnected }),

  setDiskWarnGb: (disk_warn_gb) =>
    set((state) => ({
      disk_warn_gb,
      disk_warning: state.disk_free_gb > 0 ? state.disk_free_gb < disk_warn_gb : state.disk_warning,
    })),

  applySnapshot: (snapshot, seq) =>
    set((state) => ({
      hydrated: true,
      lastSeq: seq !== undefined ? seq : state.lastSeq,
      mode: snapshot.mode,
      connection_state: snapshot.connection_state,
      record_state: snapshot.record_state,
      platform: snapshot.platform,
      room_id: snapshot.room_id,
      room_ref: snapshot.room_ref,
      room_title: snapshot.room_title,
      stream: snapshot.stream,
      session_id: snapshot.session_id,
      elapsed_ms: snapshot.elapsed_ms,
      cursor_ms: snapshot.cursor_ms,
      current_segment_ms: snapshot.current_segment_ms,
      bitrate_bps: snapshot.bitrate_bps,
      disk_free_gb: snapshot.disk_free_gb,
      disk_warning: snapshot.disk_warning,
      marks: [...snapshot.marks].sort((a, b) => a.ts_ms - b.ts_ms),
      gaps: snapshot.gaps,
      clips: [...snapshot.clips].sort((a, b) => b.seq_no - a.seq_no),
      last_error: snapshot.last_error,
    })),

  applySessionState: (ev, seq) =>
    set((state) => {
      const disconnected =
        ev.connection_state === "idle" ||
        ev.connection_state === "ended" ||
        ev.connection_state === "connecting";
      const startingNewSession =
        ev.record_state === "recording" &&
        ev.session_id !== null &&
        ev.session_id !== state.session_id;
      const shouldResetSessionData = disconnected || startingNewSession;

      return {
        hydrated: true,
        lastSeq: seq !== undefined ? Math.max(state.lastSeq, seq) : state.lastSeq,
        connection_state: ev.connection_state,
        record_state: ev.record_state,
        platform: ev.platform,
        room_id: ev.room_id,
        room_ref: ev.room_ref,
        room_title: ev.room_title,
        // Preserve finished session_id & clips when stopping back into previewing + stopped
        session_id: disconnected ? ev.session_id : (ev.session_id ?? state.session_id),
        stream: ev.stream,
        last_error: ev.last_error,
        ...(shouldResetSessionData
          ? {
              elapsed_ms: 0,
              cursor_ms: 0,
              current_segment_ms: 0,
              bitrate_bps: disconnected ? 0 : state.bitrate_bps,
              marks: [],
              gaps: [],
              clips: [],
            }
          : {}),
      };
    }),

  applyRecordTick: (ev, seq) =>
    set((state) => ({
      lastSeq: seq !== undefined ? Math.max(state.lastSeq, seq) : state.lastSeq,
      elapsed_ms: ev.elapsed_ms,
      cursor_ms: ev.cursor_ms,
      current_segment_ms: ev.current_segment_ms,
      bitrate_bps: ev.bitrate_bps,
      disk_free_gb: ev.disk_free_gb,
      disk_warning: ev.disk_free_gb < state.disk_warn_gb,
    })),

  applyMarkAdded: (ev, seq) =>
    set((state) => {
      const nextElapsed = Math.max(state.elapsed_ms, ev.cursor_ms, ev.mark.ts_ms);
      return {
        lastSeq: seq !== undefined ? Math.max(state.lastSeq, seq) : state.lastSeq,
        elapsed_ms: nextElapsed,
        cursor_ms: ev.cursor_ms,
        current_segment_ms: Math.max(0, nextElapsed - ev.cursor_ms),
        marks: upsertMark(state.marks, ev.mark),
      };
    }),

  applyMarkRemoved: (ev, seq) =>
    set((state) => {
      const matchesCurrent = !state.session_id || state.session_id === ev.session_id;
      return {
        lastSeq: seq !== undefined ? Math.max(state.lastSeq, seq) : state.lastSeq,
        marks: matchesCurrent
          ? state.marks.filter((m) => m.id !== ev.mark_id)
          : state.marks,
      };
    }),

  upsertMarkLocal: (mark) =>
    set((state) => ({
      elapsed_ms: Math.max(state.elapsed_ms, mark.ts_ms),
      marks: upsertMark(state.marks, mark),
    })),

  removeMarkLocal: (markId) =>
    set((state) => ({
      marks: state.marks.filter((m) => m.id !== markId),
    })),

  applyClipUpdated: (ev, seq) =>
    set((state) => {
      const belongsToCurrent =
        (state.session_id !== null && ev.clip.session_id === state.session_id) ||
        state.clips.some((c) => c.id === ev.clip.id);
      return {
        lastSeq: seq !== undefined ? Math.max(state.lastSeq, seq) : state.lastSeq,
        clips: belongsToCurrent ? upsertClip(state.clips, ev.clip) : state.clips,
      };
    }),

  applyMasterUpdated: (ev, ts, seq) =>
    set((state) => ({
      lastSeq: seq !== undefined ? Math.max(state.lastSeq, seq) : state.lastSeq,
      lastMasterEvent: { ...ev, ts },
    })),

  applySubtitleUpdated: (ev, _ts, seq) =>
    set((state) => {
      const nextSeq = seq !== undefined ? Math.max(state.lastSeq, seq) : state.lastSeq;
      if (ev.target_kind !== "clip") {
        return { lastSeq: nextSeq };
      }
      const idx = state.clips.findIndex((c) => c.id === ev.target_id);
      if (idx === -1) {
        return { lastSeq: nextSeq };
      }
      const copy = [...state.clips];
      copy[idx] = {
        ...copy[idx],
        subtitle_status: ev.subtitle_status,
        subtitle_srt_name: ev.subtitle_srt_name,
        subtitle_txt_name: ev.subtitle_txt_name,
        subtitle_json_name: ev.subtitle_json_name,
        subtitle_error: ev.subtitle_error,
      };
      return {
        lastSeq: nextSeq,
        clips: copy,
      };
    }),

  upsertClipLocal: (clip) =>
    set((state) => {
      if (clip.status === "queued") {
        const existing = state.clips.find((c) => c.id === clip.id);
        if (existing && (existing.status === "exporting" || existing.status === "ready")) {
          return state;
        }
      }
      return {
        clips: upsertClip(state.clips, clip),
      };
    }),

  removeClip: (clipId) =>
    set((state) => ({
      clips: state.clips.filter((c) => c.id !== clipId),
    })),

  applyAlert: (ev, ts, seq) =>
    set((state) => {
      const next = state.alerts.filter((a) => a.id !== ev.id);
      if (ev.active) {
        next.unshift({ ...ev, ts });
      }
      return {
        lastSeq: seq !== undefined ? Math.max(state.lastSeq, seq) : state.lastSeq,
        alerts: next.slice(0, 8),
      };
    }),

  dismissAlert: (id) =>
    set((state) => ({
      alerts: state.alerts.filter((a) => a.id !== id),
    })),
}));
