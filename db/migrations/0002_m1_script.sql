-- M1: script & storyboard fields.
-- Applied once by app.database.apply_migrations(); recorded in schema_migrations.
-- M0's db/schema.sql stays the bootstrap definition; every later change lands here.

ALTER TABLE projects ADD COLUMN IF NOT EXISTS premise TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS episode_count INTEGER
    CHECK (episode_count IS NULL OR episode_count > 0);
ALTER TABLE projects ADD COLUMN IF NOT EXISTS logline TEXT;

ALTER TABLE characters ADD COLUMN IF NOT EXISTS role TEXT;
ALTER TABLE characters ADD COLUMN IF NOT EXISTS personality TEXT;

ALTER TABLE episodes ADD COLUMN IF NOT EXISTS end_hook TEXT;

ALTER TABLE shots ADD COLUMN IF NOT EXISTS tags JSONB;

ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS attempt INTEGER NOT NULL DEFAULT 1;
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS ok BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS error TEXT;
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS prompt_sha TEXT;
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS episode_id UUID
    REFERENCES episodes(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS ix_shots_importance ON shots(importance);
CREATE INDEX IF NOT EXISTS ix_llm_calls_episode ON llm_calls(episode_id);
