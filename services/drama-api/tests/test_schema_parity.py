"""Guard against drift between ``db/schema.sql`` and the SQLAlchemy tables."""

import re

import pytest

from app.database import MIGRATIONS_DIR, SCHEMA_PATH
from app.models.tables import metadata

_TABLE_BLOCK = re.compile(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+) \((.*?)\n\);", re.S)
_COLUMN = re.compile(r"^\s{4}([a-z_]+)\s", re.M)


def _sql_tables() -> dict[str, set[str]]:
    text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (SCHEMA_PATH, *sorted(MIGRATIONS_DIR.glob("*.sql")))
    )
    return {
        name: set(_COLUMN.findall(body))
        for name, body in _TABLE_BLOCK.findall(text)
        if name != "schema_migrations"
    }


def test_schema_file_is_parsable():
    tables = _sql_tables()

    assert {"projects", "characters", "episodes", "shots", "assets", "llm_calls"} <= set(tables)


def test_every_sql_table_has_a_model():
    for name in _sql_tables():
        assert name in metadata.tables, f"{name} 缺少 SQLAlchemy 定义"


@pytest.mark.parametrize("table_name", sorted(_sql_tables()))
def test_columns_match(table_name):
    sql_columns = _sql_tables()[table_name]
    model_columns = set(metadata.tables[table_name].columns.keys())

    missing = sql_columns - model_columns
    assert not missing, f"{table_name} 缺少列：{sorted(missing)}"
    # Migrations may add columns that exist only as model additions.
    extra = model_columns - sql_columns
    allowed_extra = {
        "aspect_ratio",
        "target_duration_sec",
        "content_mode",
        "premise",
        "episode_count",
        "logline",
        "role",
        "personality",
        "end_hook",
        "tags",
        "attempt",
        "ok",
        "error",
        "prompt_sha",
        "episode_id",
        "render_style",
        "subtitle_color",
        "shot_type",
        "background_key",
        "layers_json",
        "transition_in",
        "overlay",
        "style_ref_url",
        "bgm_url",
        "bgm_volume",
        "output_resolution",
        "script_format",
        "sfx_json",
        "capcut_imported_at",
        "edit_mode",
        "edited_render_id",
    }
    assert extra <= allowed_extra


def test_migration_adds_m1_columns():
    files = sorted(path.name for path in MIGRATIONS_DIR.glob("*.sql"))
    assert files and files[0].startswith("0002")

    text = (MIGRATIONS_DIR / files[0]).read_text(encoding="utf-8")
    for column in (
        "premise",
        "episode_count",
        "logline",
        "role",
        "personality",
        "end_hook",
        "tags",
    ):
        assert column in text
    assert "ADD COLUMN IF NOT EXISTS" in text
    assert "llm_calls" in text
