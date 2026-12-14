-- M3 Wave 2: offline subtitle transcription tracking for clips and sessions

ALTER TABLE clips ADD COLUMN subtitle_status TEXT NOT NULL DEFAULT 'idle' CHECK (subtitle_status IN ('idle', 'queued', 'running', 'ready', 'failed'));
ALTER TABLE clips ADD COLUMN subtitle_srt_name TEXT;
ALTER TABLE clips ADD COLUMN subtitle_txt_name TEXT;
ALTER TABLE clips ADD COLUMN subtitle_json_name TEXT;
ALTER TABLE clips ADD COLUMN subtitle_error TEXT;

ALTER TABLE record_sessions ADD COLUMN master_subtitle_status TEXT NOT NULL DEFAULT 'idle' CHECK (master_subtitle_status IN ('idle', 'queued', 'running', 'ready', 'failed'));
ALTER TABLE record_sessions ADD COLUMN master_subtitle_srt_name TEXT;
ALTER TABLE record_sessions ADD COLUMN master_subtitle_txt_name TEXT;
ALTER TABLE record_sessions ADD COLUMN master_subtitle_json_name TEXT;
ALTER TABLE record_sessions ADD COLUMN master_subtitle_error TEXT;
