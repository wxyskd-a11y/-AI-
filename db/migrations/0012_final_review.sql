CREATE TABLE final_review_jobs (
    render_task_id UUID PRIMARY KEY REFERENCES render_tasks(id) ON DELETE CASCADE,
    episode_id UUID NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'running', 'awaiting_human', 'approved', 'changes_requested', 'failed'
    )),
    report JSONB,
    reviewer_note TEXT,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX ix_final_review_queue ON final_review_jobs(status, created_at);
