CREATE TABLE image_tasks (
    id UUID PRIMARY KEY,
    task_type TEXT NOT NULL CHECK (task_type IN ('character_refs', 'episode_shots')),
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    episode_id UUID REFERENCES episodes(id) ON DELETE CASCADE,
    params JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'partial_failed', 'failed')),
    result JSONB,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    CHECK (
        (task_type = 'character_refs' AND episode_id IS NULL)
        OR (task_type = 'episode_shots' AND episode_id IS NOT NULL)
    )
);

CREATE UNIQUE INDEX uq_image_tasks_active_project_refs ON image_tasks (project_id)
    WHERE task_type = 'character_refs' AND status IN ('queued', 'running');
CREATE UNIQUE INDEX uq_image_tasks_active_episode_shots ON image_tasks (episode_id)
    WHERE task_type = 'episode_shots' AND status IN ('queued', 'running');
CREATE INDEX ix_image_tasks_status_created ON image_tasks (status, created_at);
