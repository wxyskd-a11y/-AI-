-- Same-canvas PNG parts for individually animated character layers.
CREATE TABLE IF NOT EXISTS character_rigs (
    character_id UUID NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    view TEXT NOT NULL CHECK (view IN ('front', 'back')),
    width INTEGER NOT NULL CHECK (width > 0),
    height INTEGER NOT NULL CHECK (height > 0),
    parts JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (character_id, view)
);
CREATE INDEX IF NOT EXISTS ix_character_rigs_project ON character_rigs (project_id);
