"""POST /script/episode: scene script generation and storage."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.tables import episodes, projects
from app.providers.llm.base import LLMExhaustedError
from app.services import script_service
from app.services.script_service import NotFound
from tests.helpers import call_rows, seed_outline


def _episode(engine, episode_no: int = 1) -> dict:
    with engine.connect() as connection:
        rows = connection.execute(
            select(episodes).where(episodes.c.episode_no == episode_no)
        ).mappings()
        return dict(rows.one())


def test_episode_script_is_stored(engine, provider_factory):
    provider = provider_factory("outline_ok", "episode_ok")
    _project_id, episode_ids = seed_outline(engine, provider)

    outcome = script_service.generate_episode_script(engine, provider, episode_ids[1])

    row = _episode(engine)
    stored = (
        json.loads(row["script_json"])
        if isinstance(row["script_json"], str)
        else row["script_json"]
    )
    assert row["status"] == "scripted"
    assert stored["episode_no"] == 1
    assert len(stored["scenes"]) == 4
    assert stored["scenes"][0]["beats"]
    assert outcome.episode_no == 1
    assert outcome.attempts == 1
    assert outcome.warnings == []

    with engine.connect() as connection:
        project = connection.execute(select(projects)).mappings().one()
    assert project["status"] == "scripted"


def test_episode_prompt_uses_names_not_appearances(engine, provider_factory):
    provider = provider_factory("outline_ok", "episode_ok")
    _project_id, episode_ids = seed_outline(engine, provider)

    script_service.generate_episode_script(engine, provider, episode_ids[1])

    prompt = provider.calls[1][1]["content"]
    assert "林晚" in prompt
    assert "黑色长直发" not in prompt


def test_episode_records_llm_call_with_episode_id(engine, provider_factory):
    provider = provider_factory("outline_ok", "episode_ok")
    _project_id, episode_ids = seed_outline(engine, provider)

    script_service.generate_episode_script(engine, provider, episode_ids[1])

    rows = call_rows(engine, purpose="episode")
    assert len(rows) == 1
    assert rows[0]["episode_id"] == episode_ids[1]


def test_episode_requires_existing_record(engine, provider_factory):
    provider = provider_factory("episode_ok")

    with pytest.raises(NotFound, match="剧集不存在"):
        script_service.generate_episode_script(engine, provider, uuid4())


def test_episode_invalid_json_is_retried(engine, provider_factory):
    provider = provider_factory("outline_ok", "storyboard_invalid_json", "episode_ok")
    _project_id, episode_ids = seed_outline(engine, provider)

    outcome = script_service.generate_episode_script(engine, provider, episode_ids[1])

    assert outcome.attempts == 2
    assert _episode(engine)["status"] == "scripted"


def test_episode_exhaustion_keeps_previous_state(engine, provider_factory):
    provider = provider_factory(
        "outline_ok",
        "storyboard_invalid_json",
        "storyboard_invalid_json",
        "storyboard_invalid_json",
    )
    _project_id, episode_ids = seed_outline(engine, provider)

    with pytest.raises(LLMExhaustedError):
        script_service.generate_episode_script(engine, provider, episode_ids[1])

    row = _episode(engine)
    assert row["script_json"] is None
    assert row["status"] == "draft"
