"""Shared helpers for the M1 test-suite."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from app.models.script import OutlineRequest, Shot
from app.models.tables import llm_calls
from app.services import script_service


def outline_request(**overrides) -> OutlineRequest:
    payload = {
        "genre": "重生逆袭",
        "premise": "被未婚夫与闺蜜联手害死的林晚重生回订婚宴当晚，她决定先一步掀了桌子。",
        "episode_count": 3,
        "target_duration_sec": 72,
    }
    payload.update(overrides)
    return OutlineRequest(**payload)


def call_rows(engine, purpose: str | None = None) -> list[dict]:
    with engine.connect() as connection:
        statement = select(llm_calls).order_by(llm_calls.c.created_at, llm_calls.c.attempt)
        if purpose:
            statement = statement.where(llm_calls.c.purpose == purpose)
        return [dict(row) for row in connection.execute(statement).mappings().all()]


def seed_outline(engine, provider) -> tuple[UUID, dict[int, UUID]]:
    outcome = script_service.create_outline(engine, provider, outline_request())
    return outcome.project_id, outcome.episode_ids


def seed_episode(engine, provider) -> UUID:
    """Outline + script for episode 1; returns the episode id."""
    _project_id, episode_ids = seed_outline(engine, provider)
    episode_id = episode_ids[1]
    script_service.generate_episode_script(engine, provider, episode_id)
    return episode_id


def make_shot(number: int, **overrides) -> Shot:
    payload = {
        "shot_no": number,
        "scene": "场景1 酒店洗手间",
        "shot_size": "medium",
        "camera_move": "缓慢推进",
        "visual_prompt": (
            "中景，林晚站在洗手台前抬头看向镜面，冷白顶光从上方打下，画面中部构图，四周留白"
        ),
        "dialogue": [],
        "narration": "",
        "importance": "mid",
        "render_mode": "still_motion",
        "motion_preset": "static",
        "tags": ["测试"],
    }
    payload.update(overrides)
    return Shot(**payload)
