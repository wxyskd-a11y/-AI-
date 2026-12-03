CREATE TABLE render_tasks (
    id UUID PRIMARY KEY,
    episode_id UUID NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    result JSONB,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX uq_render_tasks_active_episode ON render_tasks (episode_id)
    WHERE status IN ('queued', 'running');
CREATE INDEX ix_render_tasks_status_created ON render_tasks (status, created_at);
