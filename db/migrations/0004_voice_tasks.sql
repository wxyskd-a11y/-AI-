CREATE TABLE voice_tasks (
    id UUID PRIMARY KEY,
    episode_id UUID NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'partial_failed', 'failed')),
    result JSONB,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE UNIQUE INDEX uq_voice_tasks_active_episode ON voice_tasks (episode_id)
    WHERE status IN ('queued', 'running');
CREATE INDEX ix_voice_tasks_status_created ON voice_tasks (status, created_at);
