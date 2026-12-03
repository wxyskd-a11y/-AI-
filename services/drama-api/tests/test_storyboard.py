"""POST /storyboard/split: shot persistence, caps and downgrades."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.script import MOTION_PRESETS, Importance, RenderMode
from app.models.tables import shots
from app.providers.llm.base import LLMExhaustedError
from app.services import script_service, storyboard_service
from app.services.script_service import NotFound
from tests.helpers import call_rows, seed_outline


def _shot_rows(engine) -> list[dict]:
    with engine.connect() as connection:
        rows = connection.execute(select(shots).order_by(shots.c.shot_no)).mappings().all()
    return [dict(row) for row in rows]


def _episode_ready(engine, provider_factory, *, script: str = "episode_ok"):
    provider = provider_factory("outline_ok", script, "storyboard_ok")
    _project_id, episode_ids = seed_outline(engine, provider)
    script_service.generate_episode_script(engine, provider, episode_ids[1])
    return provider, episode_ids[1]


def test_split_persists_valid_shots(engine, provider_factory):
    provider, episode_id = _episode_ready(engine, provider_factory)

    outcome = storyboard_service.split_storyboard(engine, provider, episode_id)

    rows = _shot_rows(engine)
    assert len(rows) == 15
    assert [row["shot_no"] for row in rows] == list(range(1, 16))
    for row in rows:
        assert row["scene"]
        assert row["shot_size"]
        assert row["camera_move"]
        assert 20 <= len(row["visual_prompt"]) <= 800
        assert row["importance"] in {"low", "mid", "high"}
        assert row["render_mode"] in {"still_motion", "ai_video"}
        assert row["motion_preset"] in set(MOTION_PRESETS)
        assert isinstance(row["dialogue_json"], list | str)
        assert row["status"] == "pending"
        assert row["retry_count"] == 0

    high = [row for row in rows if row["importance"] == "high"]
    assert len(high) == 3
    assert outcome.stats["shot_count"] == 15
    assert outcome.stats["high_ratio"] <= 0.2
    assert outcome.stats["downgraded_shots"] == []


def test_visual_prompt_has_no_appearance_or_text(engine, provider_factory):
    provider, episode_id = _episode_ready(engine, provider_factory)

    storyboard_service.split_storyboard(engine, provider, episode_id)

    forbidden = ("黑色长直发", "三七分背头", "栗色大波浪", "寸头", "鹅蛋脸", "金丝边眼镜")
    for row in _shot_rows(engine):
        prompt = row["visual_prompt"]
        assert not any(token in prompt for token in forbidden)
        assert "字幕" not in prompt and "文字" not in prompt


def test_dialogue_is_stored_as_structured_lines(engine, provider_factory):
    provider, episode_id = _episode_ready(engine, provider_factory)

    storyboard_service.split_storyboard(engine, provider, episode_id)

    for row in _shot_rows(engine):
        lines = row["dialogue_json"]
        if isinstance(lines, str):
            lines = json.loads(lines)
        for line in lines:
            assert set(line) == {"speaker", "text", "emotion"}
            assert len(line["text"]) <= 25


def test_high_ratio_over_limit_is_downgraded(engine, provider_factory):
    provider = provider_factory("outline_ok", "episode_ok", "storyboard_too_many_high")
    _project_id, episode_ids = seed_outline(engine, provider)
    script_service.generate_episode_script(engine, provider, episode_ids[1])

    outcome = storyboard_service.split_storyboard(engine, provider, episode_ids[1])

    rows = _shot_rows(engine)
    high = [row for row in rows if row["importance"] == "high"]
    assert len(high) == 3
    assert len(outcome.stats["downgraded_shots"]) == 5
    downgraded = [row for row in rows if row["upgrade_reason"]]
    assert len(downgraded) == 5
    assert all("20%" in row["upgrade_reason"] for row in downgraded)
    assert all(row["render_mode"] == "still_motion" for row in downgraded)


def test_extra_shots_are_truncated(engine, provider_factory):
    provider = provider_factory("outline_ok", "episode_ok", "storyboard_too_many_shots")
    _project_id, episode_ids = seed_outline(engine, provider)
    script_service.generate_episode_script(engine, provider, episode_ids[1])

    outcome = storyboard_service.split_storyboard(engine, provider, episode_ids[1])

    rows = _shot_rows(engine)
    assert len(rows) == 18
    assert [row["shot_no"] for row in rows] == list(range(1, 19))
    assert any("18" in warning for warning in outcome.warnings)


def test_too_few_shots_triggers_retry(engine, provider_factory):
    provider = provider_factory("outline_ok", "episode_ok", "storyboard_too_few", "storyboard_ok")
    _project_id, episode_ids = seed_outline(engine, provider)
    script_service.generate_episode_script(engine, provider, episode_ids[1])

    outcome = storyboard_service.split_storyboard(engine, provider, episode_ids[1])

    assert outcome.attempts == 2
    assert len(_shot_rows(engine)) == 15


def test_split_without_script_raises_value_error(engine, provider_factory):
    provider = provider_factory("outline_ok")
    _project_id, episode_ids = seed_outline(engine, provider)

    with pytest.raises(ValueError, match="还没有剧本"):
        storyboard_service.split_storyboard(engine, provider, episode_ids[1])


def test_split_unknown_episode_raises_not_found(engine, provider_factory):
    provider = provider_factory("storyboard_ok")

    with pytest.raises(NotFound):
        storyboard_service.split_storyboard(engine, provider, uuid4())


def test_split_is_idempotent(engine, provider_factory):
    provider = provider_factory("outline_ok", "episode_ok", "storyboard_ok", "storyboard_ok")
    _project_id, episode_ids = seed_outline(engine, provider)
    script_service.generate_episode_script(engine, provider, episode_ids[1])

    storyboard_service.split_storyboard(engine, provider, episode_ids[1])
    storyboard_service.split_storyboard(engine, provider, episode_ids[1])

    assert len(_shot_rows(engine)) == 15
    assert len(call_rows(engine, purpose="storyboard")) == 2


def test_split_exhaustion_leaves_no_shots(engine, provider_factory):
    provider = provider_factory(
        "outline_ok", "episode_ok", "storyboard_too_few", "storyboard_too_few", "storyboard_too_few"
    )
    _project_id, episode_ids = seed_outline(engine, provider)
    script_service.generate_episode_script(engine, provider, episode_ids[1])

    with pytest.raises(LLMExhaustedError):
        storyboard_service.split_storyboard(engine, provider, episode_ids[1])

    assert _shot_rows(engine) == []


def test_high_shots_keep_ai_video(engine, provider_factory):
    provider, episode_id = _episode_ready(engine, provider_factory)

    storyboard_service.split_storyboard(engine, provider, episode_id)

    rows = _shot_rows(engine)
    for row in rows:
        if row["importance"] == Importance.high.value:
            assert row["render_mode"] == RenderMode.ai_video.value
        else:
            assert row["render_mode"] == RenderMode.still_motion.value
