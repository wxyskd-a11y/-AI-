-- M8: style reference, async AI sprite generation tasks, BGM/SFX mixing, 1080p output, and skit format.

ALTER TABLE projects ADD COLUMN IF NOT EXISTS style_ref_url TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS bgm_url TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS bgm_volume NUMERIC(4, 2) NOT NULL DEFAULT 0.20
    CHECK (bgm_volume >= 0 AND bgm_volume <= 1);
ALTER TABLE projects ADD COLUMN IF NOT EXISTS output_resolution TEXT NOT NULL DEFAULT '720p'
    CHECK (output_resolution IN ('720p', '1080p'));
ALTER TABLE projects ADD COLUMN IF NOT EXISTS script_format TEXT NOT NULL DEFAULT 'serial'
    CHECK (script_format IN ('serial', 'skit'));

ALTER TABLE shots ADD COLUMN IF NOT EXISTS sfx_json JSONB NOT NULL DEFAULT '[]'::jsonb;

CREATE TABLE IF NOT EXISTS sprite_tasks (
    id UUID PRIMARY KEY,
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    params JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'partial_failed', 'failed')),
    result JSONB,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_sprite_tasks_status_created ON sprite_tasks (status, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sprite_tasks_active_character
    ON sprite_tasks (character_id)
    WHERE status IN ('queued', 'running');
