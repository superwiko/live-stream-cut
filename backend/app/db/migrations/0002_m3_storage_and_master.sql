-- M3 storage base_dir isolation and master MP4 export tracking

ALTER TABLE record_sessions ADD COLUMN base_dir TEXT NOT NULL DEFAULT '';
ALTER TABLE record_sessions ADD COLUMN master_mp4_name TEXT;
ALTER TABLE record_sessions ADD COLUMN master_export_status TEXT NOT NULL DEFAULT 'idle' CHECK (master_export_status IN ('idle', 'exporting', 'ready', 'failed'));
ALTER TABLE record_sessions ADD COLUMN master_export_error TEXT;
