-- M10: human script review & rewrite gate after Gemini episode generation.

ALTER TABLE episodes ADD COLUMN IF NOT EXISTS script_review_status TEXT NOT NULL DEFAULT 'pending'
    CHECK (script_review_status IN ('pending', 'approved'));
ALTER TABLE episodes ADD COLUMN IF NOT EXISTS script_review_notes TEXT;
ALTER TABLE episodes ADD COLUMN IF NOT EXISTS script_approved_at TIMESTAMPTZ;
