-- M7: layered "puppet" comic rendering (transparent character sprites over background plates).
-- Existing projects and shots keep the M3/M4 full-image behaviour through the defaults.

ALTER TABLE projects ADD COLUMN IF NOT EXISTS render_style TEXT NOT NULL DEFAULT 'full_image'
    CHECK (render_style IN ('full_image', 'puppet'));

ALTER TABLE characters ADD COLUMN IF NOT EXISTS subtitle_color TEXT
    CHECK (subtitle_color IS NULL OR subtitle_color ~ '^#[0-9A-Fa-f]{6}$');

ALTER TABLE shots ADD COLUMN IF NOT EXISTS shot_type TEXT NOT NULL DEFAULT 'full_image'
    CHECK (shot_type IN ('full_image', 'puppet'));
ALTER TABLE shots ADD COLUMN IF NOT EXISTS background_key TEXT;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS layers_json JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS transition_in TEXT NOT NULL DEFAULT 'cut'
    CHECK (transition_in IN ('cut', 'fade_black', 'flash'));
ALTER TABLE shots ADD COLUMN IF NOT EXISTS overlay TEXT NOT NULL DEFAULT 'none'
    CHECK (overlay IN ('none', 'halftone'));

CREATE TABLE IF NOT EXISTS character_sprites (
    id UUID PRIMARY KEY,
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    expression TEXT NOT NULL,
    view TEXT NOT NULL CHECK (view IN ('front', 'back')),
    variant TEXT NOT NULL CHECK (variant IN ('base', 'mouth_open', 'eyes_closed')),
    url TEXT NOT NULL,
    width INTEGER NOT NULL CHECK (width > 0),
    height INTEGER NOT NULL CHECK (height > 0),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_character_sprites_slot
    ON character_sprites (character_id, expression, view, variant);
CREATE INDEX IF NOT EXISTS ix_character_sprites_project ON character_sprites (project_id);

CREATE TABLE IF NOT EXISTS scene_backgrounds (
    id UUID PRIMARY KEY,
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    url TEXT NOT NULL,
    width INTEGER NOT NULL CHECK (width > 0),
    height INTEGER NOT NULL CHECK (height > 0),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_scene_backgrounds_key ON scene_backgrounds (project_id, key);
