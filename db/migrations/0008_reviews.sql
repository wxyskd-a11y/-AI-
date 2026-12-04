CREATE TABLE reviews (
    id UUID PRIMARY KEY,
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    episode_id UUID NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    stage TEXT NOT NULL CHECK (stage IN ('script', 'images', 'final')),
    auto_status TEXT NOT NULL CHECK (auto_status IN ('pass', 'warn', 'fail')),
    decision TEXT NOT NULL DEFAULT 'pending'
        CHECK (decision IN ('pending', 'approved', 'rejected')),
    issues_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    metrics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    reviewer_note TEXT,
    flagged_shots JSONB NOT NULL DEFAULT '[]'::jsonb,
    decided_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX ix_reviews_episode_stage_created ON reviews (episode_id, stage, created_at);
CREATE INDEX ix_reviews_project_stage ON reviews (project_id, stage);
