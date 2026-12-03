import pytest
from sqlalchemy import select

from app.models.script import OutlineRequest, StoryboardOut
from app.models.tables import projects
from app.project_config import shot_count_range
from app.rules import BusinessRuleError, finalize_shots, validate_storyboard_shape
from app.services.script_service import create_outline
from tests.helpers import make_shot


@pytest.mark.parametrize(
    "duration, expected",
    [
        (1, (1, 1)),
        (6, (1, 1)),
        (72, (12, 18)),
        (75, (13, 18)),
        (120, (20, 30)),
        (180, (30, 45)),
        (360, (60, 90)),
    ],
)
def test_shot_range_uses_duration(duration, expected):
    assert shot_count_range(duration) == expected


def test_omitted_settings_are_persisted_with_new_defaults(engine, provider_factory):
    request = OutlineRequest(genre="测试", premise="项目默认配置测试", episode_count=3)
    outcome = create_outline(engine, provider_factory("outline_ok"), request)
    with engine.connect() as connection:
        project = (
            connection.execute(select(projects).where(projects.c.id == outcome.project_id))
            .mappings()
            .one()
        )
    assert project["aspect_ratio"] == "16:9"
    assert project["target_duration_sec"] == 180
    assert project["content_mode"] == "original"


def test_dynamic_range_controls_retry_and_truncation():
    out = StoryboardOut(shots=[make_shot(n) for n in range(1, 16)])
    validate_storyboard_shape(out, 72)
    with pytest.raises(BusinessRuleError, match="至少 30"):
        validate_storyboard_shape(out, 180)
    with pytest.raises(BusinessRuleError, match="过多"):
        validate_storyboard_shape(out, 12)
    large = StoryboardOut(shots=[make_shot(n) for n in range(1, 76)])
    validate_storyboard_shape(large, 360)
    assert len(finalize_shots(large, 360).shots) == 75
    assert len(finalize_shots(large, 180).shots) == 45


def test_short_episode_still_limits_high_to_twenty_percent():
    out = StoryboardOut(shots=[make_shot(1, importance="high", render_mode="ai_video")])
    final = finalize_shots(out, 4)
    assert final.shots[0].importance == "mid"
    assert final.shots[0].render_mode == "still_motion"
