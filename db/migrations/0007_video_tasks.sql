CREATE TABLE video_tasks (
    id UUID PRIMARY KEY,
    episode_id UUID NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'partial_failed', 'failed')),
    overwrite BOOLEAN NOT NULL,
    result JSONB,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX uq_video_tasks_active_episode ON video_tasks (episode_id)
    WHERE status IN ('queued', 'running');
CREATE INDEX ix_video_tasks_status_created ON video_tasks (status, created_at);
