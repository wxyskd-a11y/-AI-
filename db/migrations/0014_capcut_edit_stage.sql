ALTER TABLE render_tasks ADD COLUMN edit_mode TEXT NOT NULL DEFAULT 'direct'
    CHECK (edit_mode IN ('direct', 'capcut'));

ALTER TABLE final_review_jobs DROP CONSTRAINT final_review_jobs_status_check;
ALTER TABLE final_review_jobs ADD CONSTRAINT final_review_jobs_status_check
    CHECK (status IN ('awaiting_edit', 'edited', 'queued', 'running', 'awaiting_human',
                      'approved', 'changes_requested', 'failed'));
ALTER TABLE final_review_jobs ADD COLUMN edited_render_id UUID
    REFERENCES render_tasks(id) ON DELETE SET NULL;
