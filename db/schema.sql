-- M0 bootstrap: repeatable, transactional when run by drama-api.
-- Future schema changes must use versioned migrations rather than editing this alone.
CREATE SCHEMA IF NOT EXISTS n8n;

CREATE OR REPLACE FUNCTION public.set_updated_at()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$$;

CREATE TABLE IF NOT EXISTS projects (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    title TEXT NOT NULL,
    genre TEXT,
    style_notes TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS characters (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    appearance_prompt TEXT,
    ref_image_url TEXT,
    voice_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS episodes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    episode_no INTEGER NOT NULL CHECK (episode_no > 0),
    title TEXT,
    summary TEXT,
    script_json JSONB,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (project_id, episode_no)
);

CREATE TABLE IF NOT EXISTS shots (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    episode_id UUID NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    shot_no INTEGER NOT NULL CHECK (shot_no > 0),
    scene TEXT,
    shot_size TEXT,
    camera_move TEXT,
    visual_prompt TEXT,
    dialogue_json JSONB,
    narration TEXT,
    importance TEXT NOT NULL DEFAULT 'mid' CHECK (importance IN ('low', 'mid', 'high')),
    render_mode TEXT NOT NULL DEFAULT 'still_motion'
        CHECK (render_mode IN ('still_motion', 'ai_video')),
    motion_preset TEXT,
    duration_sec NUMERIC(10, 3) CHECK (duration_sec > 0),
    image_url TEXT,
    video_url TEXT,
    audio_url TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'image_done', 'audio_done', 'rendered', 'failed')),
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    cost NUMERIC(14, 6) NOT NULL DEFAULT 0 CHECK (cost >= 0),
    upgrade_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (episode_id, shot_no)
);

CREATE TABLE IF NOT EXISTS assets (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    url TEXT NOT NULL,
    meta_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    purpose TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
    completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
    cost_estimate NUMERIC(14, 6) NOT NULL DEFAULT 0 CHECK (cost_estimate >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ix_projects_status ON projects(status);
CREATE INDEX IF NOT EXISTS ix_characters_project ON characters(project_id);
-- The composite UNIQUE indexes cover project_id / episode_id lookups too.
CREATE INDEX IF NOT EXISTS ix_episodes_status ON episodes(status);
CREATE INDEX IF NOT EXISTS ix_shots_episode_status ON shots(episode_id, status);
CREATE INDEX IF NOT EXISTS ix_assets_project_kind ON assets(project_id, kind);
CREATE INDEX IF NOT EXISTS ix_llm_calls_created_at ON llm_calls(created_at);
CREATE INDEX IF NOT EXISTS ix_llm_calls_provider_model ON llm_calls(provider, model);

DO $$
DECLARE table_name TEXT;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'projects', 'characters', 'episodes', 'shots', 'assets', 'llm_calls'
    ] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS update_timestamp ON public.%I', table_name);
        EXECUTE format(
            'CREATE TRIGGER update_timestamp BEFORE UPDATE ON public.%I '
            'FOR EACH ROW EXECUTE FUNCTION public.set_updated_at()', table_name
        );
    END LOOP;
END;
$$;
