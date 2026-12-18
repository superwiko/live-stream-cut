-- v0.2.1: persistent recording bookmarks and timeline marks (cut, skip, mark)

CREATE TABLE IF NOT EXISTS session_marks (
  id         TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES record_sessions(id) ON DELETE CASCADE,
  kind       TEXT NOT NULL CHECK (kind IN ('cut', 'skip', 'mark')),
  ts_ms      INTEGER NOT NULL CHECK (ts_ms >= 0),
  clip_id    TEXT,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_session_marks_session_ts
  ON session_marks(session_id, ts_ms ASC, created_at ASC);
