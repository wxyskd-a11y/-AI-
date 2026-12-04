"""SQLAlchemy Core table objects for the drama database.

`db/schema.sql` plus `db/migrations/*.sql` stay the source of truth for the
PostgreSQL layout.  These mirrored ``Table`` objects give the application one
query API, and let the unit-test suite build a throwaway SQLite database on a
machine without Docker.  ``tests/test_schema_parity.py`` keeps the two in sync.

Types are chosen so that a single definition works on both backends:
``JSON`` is promoted to ``JSONB`` under PostgreSQL and ``Uuid`` becomes a
native UUID column there.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()

#: JSONB on PostgreSQL, TEXT-backed JSON on SQLite.
JsonType = JSON().with_variant(JSONB(), "postgresql")

#: NUMERIC on PostgreSQL; SQLite has no exact numeric type, so tests use REAL.
MoneyType = Numeric(14, 6).with_variant(Float(), "sqlite")
DurationType = Numeric(10, 3).with_variant(Float(), "sqlite")


def utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp for column defaults."""
    return datetime.now(UTC)


projects = Table(
    "projects",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("title", Text, nullable=False),
    Column("genre", Text),
    Column("style_notes", Text),
    Column("aspect_ratio", Text, nullable=False, server_default="16:9"),
    Column("target_duration_sec", Integer, nullable=False, server_default="180"),
    Column("content_mode", Text, nullable=False, server_default="original"),
    Column("premise", Text),
    Column("episode_count", Integer),
    Column("logline", Text),
    Column("status", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

characters = Table(
    "characters",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column(
        "project_id",
        Uuid(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("name", Text, nullable=False),
    Column("role", Text),
    Column("personality", Text),
    Column("appearance_prompt", Text),
    Column("ref_image_url", Text),
    Column("voice_id", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Index("ix_characters_project", "project_id"),
)

episodes = Table(
    "episodes",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column(
        "project_id",
        Uuid(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("episode_no", Integer, nullable=False),
    Column("title", Text),
    Column("summary", Text),
    Column("end_hook", Text),
    Column("script_json", JsonType),
    Column("status", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Index("ix_episodes_status", "status"),
    Index("uq_episodes_project_no", "project_id", "episode_no", unique=True),
)

shots = Table(
    "shots",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column(
        "episode_id",
        Uuid(as_uuid=True),
        ForeignKey("episodes.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("shot_no", Integer, nullable=False),
    Column("scene", Text),
    Column("shot_size", Text),
    Column("camera_move", Text),
    Column("visual_prompt", Text),
    Column("dialogue_json", JsonType),
    Column("narration", Text),
    Column("importance", Text, nullable=False),
    Column("render_mode", Text, nullable=False),
    Column("motion_preset", Text),
    Column("duration_sec", DurationType),
    Column("image_url", Text),
    Column("video_url", Text),
    Column("audio_url", Text),
    Column("status", Text, nullable=False),
    Column("retry_count", Integer, nullable=False),
    Column("cost", MoneyType),
    Column("upgrade_reason", Text),
    Column("tags", JsonType),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Index("ix_shots_episode_status", "episode_id", "status"),
    Index("ix_shots_importance", "importance"),
    Index("uq_shots_episode_no", "episode_id", "shot_no", unique=True),
)

assets = Table(
    "assets",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column(
        "project_id",
        Uuid(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("kind", Text, nullable=False),
    Column("url", Text, nullable=False),
    Column("meta_json", JsonType, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Index("ix_assets_project_kind", "project_id", "kind"),
)

llm_calls = Table(
    "llm_calls",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("provider", Text, nullable=False),
    Column("model", Text, nullable=False),
    Column("purpose", Text, nullable=False),
    Column("prompt_tokens", Integer, nullable=False),
    Column("completion_tokens", Integer, nullable=False),
    Column("cost_estimate", MoneyType, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("ok", Boolean, nullable=False),
    Column("error", Text),
    Column("prompt_sha", Text),
    Column("episode_id", Uuid(as_uuid=True), ForeignKey("episodes.id", ondelete="SET NULL")),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Index("ix_llm_calls_created_at", "created_at"),
    Index("ix_llm_calls_provider_model", "provider", "model"),
    Index("ix_llm_calls_episode", "episode_id"),
)

active_voice_tasks = text("status IN ('queued', 'running')")
voice_tasks = Table(
    "voice_tasks",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column(
        "episode_id",
        Uuid(as_uuid=True),
        ForeignKey("episodes.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("status", Text, nullable=False),
    Column("result", JsonType),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("status IN ('queued', 'running', 'completed', 'partial_failed', 'failed')"),
    Index("ix_voice_tasks_status_created", "status", "created_at"),
    Index(
        "uq_voice_tasks_active_episode",
        "episode_id",
        unique=True,
        postgresql_where=active_voice_tasks,
        sqlite_where=active_voice_tasks,
    ),
)

active_character_ref_tasks = text(
    "task_type = 'character_refs' AND status IN ('queued', 'running')"
)
active_episode_shot_tasks = text("task_type = 'episode_shots' AND status IN ('queued', 'running')")
image_tasks = Table(
    "image_tasks",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("task_type", Text, nullable=False),
    Column(
        "project_id",
        Uuid(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "episode_id",
        Uuid(as_uuid=True),
        ForeignKey("episodes.id", ondelete="CASCADE"),
    ),
    Column("params", JsonType, nullable=False),
    Column("status", Text, nullable=False),
    Column("result", JsonType),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("task_type IN ('character_refs', 'episode_shots')"),
    CheckConstraint("status IN ('queued', 'running', 'completed', 'partial_failed', 'failed')"),
    CheckConstraint(
        "(task_type = 'character_refs' AND episode_id IS NULL) "
        "OR (task_type = 'episode_shots' AND episode_id IS NOT NULL)"
    ),
    Index("ix_image_tasks_status_created", "status", "created_at"),
    Index(
        "uq_image_tasks_active_project_refs",
        "project_id",
        unique=True,
        postgresql_where=active_character_ref_tasks,
        sqlite_where=active_character_ref_tasks,
    ),
    Index(
        "uq_image_tasks_active_episode_shots",
        "episode_id",
        unique=True,
        postgresql_where=active_episode_shot_tasks,
        sqlite_where=active_episode_shot_tasks,
    ),
)


render_tasks = Table(
    "render_tasks",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column(
        "episode_id",
        Uuid(as_uuid=True),
        ForeignKey("episodes.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("status", Text, nullable=False),
    Column("result", JsonType),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("status IN ('queued', 'running', 'completed', 'failed')"),
    Index("ix_render_tasks_status_created", "status", "created_at"),
    Index(
        "uq_render_tasks_active_episode",
        "episode_id",
        unique=True,
        postgresql_where=active_voice_tasks,
        sqlite_where=active_voice_tasks,
    ),
)


video_tasks = Table(
    "video_tasks",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column(
        "episode_id",
        Uuid(as_uuid=True),
        ForeignKey("episodes.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("status", Text, nullable=False),
    Column("overwrite", Boolean, nullable=False),
    Column("result", JsonType),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("status IN ('queued', 'running', 'completed', 'partial_failed', 'failed')"),
    Index("ix_video_tasks_status_created", "status", "created_at"),
    Index(
        "uq_video_tasks_active_episode",
        "episode_id",
        unique=True,
        postgresql_where=active_voice_tasks,
        sqlite_where=active_voice_tasks,
    ),
)


reviews = Table(
    "reviews",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column(
        "project_id",
        Uuid(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "episode_id",
        Uuid(as_uuid=True),
        ForeignKey("episodes.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("stage", Text, nullable=False),
    Column("auto_status", Text, nullable=False),
    Column("decision", Text, nullable=False, server_default="pending"),
    Column("issues_json", JsonType, nullable=False),
    Column("metrics_json", JsonType, nullable=False),
    Column("reviewer_note", Text),
    Column("flagged_shots", JsonType, nullable=False),
    Column("decided_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("stage IN ('script', 'images', 'final')"),
    CheckConstraint("auto_status IN ('pass', 'warn', 'fail')"),
    CheckConstraint("decision IN ('pending', 'approved', 'rejected')"),
    Index("ix_reviews_episode_stage_created", "episode_id", "stage", "created_at"),
    Index("ix_reviews_project_stage", "project_id", "stage"),
)


schema_migrations = Table(
    "schema_migrations",
    metadata,
    Column("version", Text, primary_key=True),
    Column("applied_at", DateTime(timezone=True), nullable=False),
)


def row_to_dict(row: Any) -> dict[str, Any]:
    """Convert a SQLAlchemy Row into a plain dict."""
    return dict(row._mapping)
