-- Backfill existing projects with the same defaults as new outline requests.
ALTER TABLE projects ADD COLUMN aspect_ratio TEXT NOT NULL DEFAULT '16:9'
    CHECK (aspect_ratio IN ('16:9', '9:16'));
ALTER TABLE projects ADD COLUMN target_duration_sec INTEGER NOT NULL DEFAULT 180
    CHECK (target_duration_sec > 0);
ALTER TABLE projects ADD COLUMN content_mode TEXT NOT NULL DEFAULT 'original'
    CHECK (content_mode IN ('original', 'fan'));
