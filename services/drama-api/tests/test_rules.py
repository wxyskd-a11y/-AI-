"""Editorial rules: shot caps, high-ratio downgrade and tag hygiene."""

import pytest
from pydantic import ValidationError

from app.models.script import EpisodeScript, Importance, OutlineOut, RenderMode, StoryboardOut
from app.rules import (
    BusinessRuleError,
    dialogue_length_warnings,
    finalize_shots,
    high_limit,
    validate_outline,
    validate_script,
    validate_storyboard_shape,
)
from tests.helpers import make_shot


def test_high_limit_is_twenty_percent_rounded_down():
    assert high_limit(10) == 2
    assert high_limit(12) == 2
    assert high_limit(15) == 3
    assert high_limit(18) == 3
    assert high_limit(1) == 0


def test_finalize_downgrades_extra_high_shots():
    shots = [make_shot(index, importance="high", render_mode="ai_video") for index in range(1, 9)]
    shots += [make_shot(index, importance="low") for index in range(9, 16)]

    result = finalize_shots(StoryboardOut(shots=shots), target_duration_sec=72)

    assert len(result.shots) == 15
    assert sum(1 for shot in result.shots if shot.importance == Importance.high) == 3
    assert result.downgraded == [4, 5, 6, 7, 8]
    assert "20%" in result.warnings[0]
    assert all(
        shot.upgrade_reason and "20%" in shot.upgrade_reason
        for shot in result.shots
        if shot.shot_no in result.downgraded
    )
    for shot in result.shots:
        if shot.importance != Importance.high:
            assert shot.render_mode == RenderMode.still_motion


def test_finalize_truncates_extra_shots_and_renumbers():
    shots = [make_shot(index) for index in range(1, 21)]

    result = finalize_shots(StoryboardOut(shots=shots), target_duration_sec=72)

    assert len(result.shots) == 18
    assert [shot.shot_no for shot in result.shots] == list(range(1, 19))
    assert any("18" in warning for warning in result.warnings)


def test_finalize_forces_still_motion_for_non_high_shots():
    shots = [make_shot(index, importance="mid", render_mode="ai_video") for index in range(1, 16)]

    result = finalize_shots(StoryboardOut(shots=shots), target_duration_sec=72)

    assert all(shot.render_mode == RenderMode.still_motion for shot in result.shots)


def test_finalize_deduplicates_tags_and_caps_them():
    shot = make_shot(1, tags=["雨夜", "雨夜", "", "对峙", "特写", "冷光", "近景"])
    shots = [shot] + [make_shot(index) for index in range(2, 16)]

    result = finalize_shots(StoryboardOut(shots=shots), target_duration_sec=72)

    assert result.shots[0].tags == ["雨夜", "对峙", "特写", "冷光"]


def test_validate_outline_rejects_wrong_episode_count():
    payload = {
        "drama_title": "重生后我踹了渣男",
        "logline": "重生回订婚宴当晚，她先一步掀了桌子，把害死自己的人一个个送回原位。",
        "characters": [
            {
                "name": "林晚",
                "role": "女主",
                "appearance_prompt": "26 岁女性，鹅蛋脸，黑色长直发及腰，常穿米白衬衫",
                "personality": "表面温顺，反击时一句话封死退路",
            }
        ],
        "episodes": [
            {"episode_no": 1, "title": "第1集", "summary": "开场" * 10, "end_hook": "她举起手机"},
            {"episode_no": 2, "title": "第2集", "summary": "升级" * 10, "end_hook": "录音被删"},
        ],
    }
    outline = OutlineOut(**payload)

    with pytest.raises(BusinessRuleError, match="3 集"):
        validate_outline(outline, 3)


def test_validate_outline_rejects_skipped_numbers():
    payload = {
        "drama_title": "剧名",
        "logline": "一句话梗概写得足够长，足以通过校验要求。",
        "characters": [
            {
                "name": "林晚",
                "role": "女主",
                "appearance_prompt": "26 岁女性，鹅蛋脸，黑色长直发及腰，常穿米白衬衫",
                "personality": "表面温顺",
            }
        ],
        "episodes": [
            {"episode_no": 1, "title": "第1集", "summary": "开场" * 10, "end_hook": "她举起手机"},
            {"episode_no": 3, "title": "第3集", "summary": "升级" * 10, "end_hook": "录音被删"},
        ],
    }
    outline = OutlineOut(**payload)

    with pytest.raises(BusinessRuleError, match="连续编号"):
        validate_outline(outline, 2)


def test_validate_script_requires_dialogue_and_action():
    script = EpisodeScript(
        episode_no=1,
        scenes=[
            {
                "scene_no": 1,
                "location": "酒店洗手间",
                "time_of_day": "夜",
                "summary": "她确认自己重生并按下录音键。",
                "beats": [{"type": "action", "text": "镜面雾气散开"}],
            },
            {
                "scene_no": 2,
                "location": "宴会厅",
                "time_of_day": "夜",
                "summary": "她当众播放录音，全场安静下来。",
                "beats": [
                    {
                        "type": "dialogue",
                        "speaker": "林晚",
                        "text": "先放段录音。",
                        "emotion": "平静",
                    }
                ],
            },
        ],
    )

    with pytest.raises(BusinessRuleError, match="对白"):
        validate_script(script)


def test_validate_script_rejects_gap_in_scene_numbers():
    script = EpisodeScript(
        episode_no=1,
        scenes=[
            {
                "scene_no": 1,
                "location": "酒店洗手间",
                "time_of_day": "夜",
                "summary": "她确认自己重生并按下录音键。",
                "beats": [
                    {"type": "action", "text": "镜面雾气散开"},
                    {
                        "type": "dialogue",
                        "speaker": "林晚",
                        "text": "还是我的手。",
                        "emotion": "震惊",
                    },
                ],
            },
            {
                "scene_no": 3,
                "location": "宴会厅",
                "time_of_day": "夜",
                "summary": "她当众播放录音，全场安静下来。",
                "beats": [
                    {"type": "action", "text": "手机举高"},
                    {
                        "type": "dialogue",
                        "speaker": "林晚",
                        "text": "先放段录音。",
                        "emotion": "平静",
                    },
                ],
            },
        ],
    )

    with pytest.raises(BusinessRuleError, match="scene_no"):
        validate_script(script)


def test_validate_storyboard_rejects_too_few_shots():
    with pytest.raises(BusinessRuleError, match="镜头数不足"):
        validate_storyboard_shape(StoryboardOut(shots=[make_shot(index) for index in range(1, 6)]))


def test_dialogue_length_warnings_reports_long_lines():
    script = EpisodeScript(
        episode_no=1,
        scenes=[
            {
                "scene_no": 1,
                "location": "酒店洗手间",
                "time_of_day": "夜",
                "summary": "她确认自己重生并按下录音键。",
                "beats": [
                    {"type": "action", "text": "镜面雾气散开"},
                    {
                        "type": "dialogue",
                        "speaker": "林晚",
                        "text": "这一句话明显超过了二十个字的上限所以应该被提示出来",
                        "emotion": "感慨",
                    },
                ],
            }
        ],
    )

    warnings = dialogue_length_warnings(script)

    assert warnings and "超过 20 字" in warnings[0]


def test_shot_model_normalizes_chinese_enums():
    shot = make_shot(
        1, shot_size="特写", importance="medium", render_mode="i2v", motion_preset="推近"
    )

    assert shot.shot_size.value == "close_up"
    assert shot.importance == Importance.mid
    assert shot.render_mode == RenderMode.ai_video
    assert shot.motion_preset.value == "push_in"


def test_shot_rejects_unknown_enum():
    with pytest.raises(ValidationError):
        make_shot(1, motion_preset="zoom_zoom")


def test_storyboard_out_requires_shots_list():
    with pytest.raises(ValidationError):
        StoryboardOut(shots=[])


def test_important_shot_keeps_ai_video():
    shots = [make_shot(1, importance="high", render_mode="ai_video")] + [
        make_shot(index) for index in range(2, 16)
    ]

    result = finalize_shots(StoryboardOut(shots=shots), target_duration_sec=72)

    assert result.shots[0].importance == Importance.high
    assert result.shots[0].render_mode == RenderMode.ai_video
    assert result.downgraded == []
