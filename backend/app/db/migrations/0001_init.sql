-- live-stream-cut initial schema (SPEC V1.0)

CREATE TABLE IF NOT EXISTS schema_version (
  version INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS params (
  key TEXT PRIMARY KEY,
  value_json TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS saved_rooms (
  room_id TEXT PRIMARY KEY,
  platform TEXT NOT NULL DEFAULT 'douyin',
  room_ref TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  archived INTEGER NOT NULL DEFAULT 0,
  last_used_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_saved_rooms_recent ON saved_rooms(archived, last_used_at DESC);

CREATE TABLE IF NOT EXISTS record_sessions (
  id TEXT PRIMARY KEY,
  platform TEXT NOT NULL DEFAULT 'douyin',
  room_id TEXT NOT NULL,
  room_ref TEXT NOT NULL,
  room_title TEXT NOT NULL DEFAULT '',
  dir_rel_path TEXT NOT NULL,
  orientation TEXT NOT NULL CHECK (orientation IN ('portrait', 'landscape')),
  width INTEGER NOT NULL,
  height INTEGER NOT NULL,
  coded_width INTEGER NOT NULL,
  coded_height INTEGER NOT NULL,
  rotation INTEGER NOT NULL DEFAULT 0,
  fps REAL NOT NULL DEFAULT 0,
  video_codec TEXT NOT NULL DEFAULT '',
  audio_codec TEXT NOT NULL DEFAULT '',
  quality_label TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK (status IN ('recording', 'stopped', 'ended', 'crash_recovered')),
  duration_ms INTEGER NOT NULL DEFAULT 0,
  raw_purged INTEGER NOT NULL DEFAULT 0,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_started ON record_sessions(started_at DESC);

CREATE TABLE IF NOT EXISTS raw_parts (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES record_sessions(id) ON DELETE CASCADE,
  part_index INTEGER NOT NULL,
  file_name TEXT NOT NULL,
  logical_start_ms INTEGER NOT NULL,
  logical_end_ms INTEGER NOT NULL DEFAULT 0,
  duration_ms INTEGER NOT NULL DEFAULT 0,
  gap_before_ms INTEGER NOT NULL DEFAULT 0,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  keyframes_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  UNIQUE (session_id, part_index)
);

CREATE TABLE IF NOT EXISTS clips (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES record_sessions(id) ON DELETE CASCADE,
  seq_no INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  start_ms INTEGER NOT NULL,
  end_ms INTEGER NOT NULL,
  duration_ms INTEGER NOT NULL,
  actual_start_ms INTEGER,
  actual_end_ms INTEGER,
  mode TEXT NOT NULL CHECK (mode IN ('copy', 'smart_cut')),
  has_gap INTEGER NOT NULL DEFAULT 0,
  gap_ms INTEGER NOT NULL DEFAULT 0,
  file_name TEXT NOT NULL,
  thumb_name TEXT,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL CHECK (status IN ('queued', 'exporting', 'ready', 'failed')),
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_clips_session ON clips(session_id, seq_no DESC);
