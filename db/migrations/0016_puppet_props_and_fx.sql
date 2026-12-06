-- M9: puppet props layer + extended manga overlays / custom FX library support.
-- Drop the original narrow CHECK constraint on shots.overlay so built-in
-- atmosphere overlays (speed_lines, spotlight, grayscale, vignette, impact_red)
-- and user-supplied library FX keys can be stored directly.

ALTER TABLE shots DROP CONSTRAINT IF EXISTS shots_overlay_check;
ALTER TABLE shots ADD COLUMN IF NOT EXISTS props_json JSONB NOT NULL DEFAULT '[]'::jsonb;
