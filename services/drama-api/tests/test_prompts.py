"""Prompt templates: files exist, render correctly and stay code-agnostic."""

import json
import re

import pytest

from app.models.script import MOTION_PRESETS, SHOT_SIZES, Character
from app.services import prompts

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Z0-9_]+)")

_LIST_DEFAULTS = {
    "MOTION_PRESETS": ", ".join(MOTION_PRESETS),
    "SHOT_SIZES": ", ".join(SHOT_SIZES),
}


def render(name: str, **overrides) -> str:
    """Render a template, filling every placeholder with a harmless default."""
    template = prompts.load(name)
    variables = {key: "占位" for key in set(_PLACEHOLDER.findall(template))}
    variables.update(_LIST_DEFAULTS)
    variables.update(overrides)
    return prompts.render(name, **variables)


def test_all_prompt_templates_exist():
    for name in ("_system", "outline", "episode", "storyboard"):
        assert (prompts.PROMPTS_DIR / f"{name}.md").is_file()


def test_render_substitutes_variables():
    text = render("outline", GENRE="重生逆袭", EPISODE_COUNT=3)

    assert "重生逆袭" in text
    assert "3" in text
    assert "{{" not in text


def test_render_reports_missing_variables():
    with pytest.raises(prompts.PromptError) as excinfo:
        prompts.render("outline", GENRE="重生逆袭")

    assert "PREMISE" in str(excinfo.value) or "EPISODE_COUNT" in str(excinfo.value)


def test_json_filter_serializes_payload():
    payload = {"a": 1, "b": "中文"}

    rendered = render("storyboard", SCRIPT_JSON=payload)

    assert '"中文"' in rendered
    assert "\\u4e2d" not in rendered


def test_json_filter_keeps_pre_serialized_strings_verbatim():
    payload = json.dumps({"a": 1}, ensure_ascii=False)

    rendered = render("storyboard", SCRIPT_JSON=payload)

    assert '"a": 1' in rendered


def test_characters_block_hides_appearances_by_default():
    cast = [
        Character(
            name="林晚",
            role="女主",
            appearance_prompt="26 岁女性，鹅蛋脸，黑色长直发及腰，常穿米白衬衫配黑西裤。",
            personality="表面温顺，反击时一句话封死退路。",
        )
    ]

    rendered = prompts.characters_block(cast)

    assert "林晚" in rendered
    assert "女主" in rendered
    assert "黑色长直发" not in rendered


def test_characters_block_can_include_appearances():
    cast = [
        Character(
            name="林晚",
            role="女主",
            appearance_prompt="26 岁女性，鹅蛋脸，黑色长直发及腰，常穿米白衬衫配黑西裤。",
            personality="表面温顺。",
        )
    ]

    rendered = prompts.characters_block(cast, with_appearance=True)

    assert "黑色长直发" in rendered


def test_system_prompt_requires_json():
    text = prompts.system_prompt()

    assert "json" in text.lower()
    assert "简体中文" in text


def test_outline_template_mentions_episode_continuity():
    text = render("outline")

    assert "episode_no" in text
    assert "连续" in text
    assert "appearance_prompt" in text


def test_storyboard_template_lists_motion_presets():
    text = render("storyboard")

    for preset in ("push_in", "pull_out", "shake", "static"):
        assert preset in text
    assert "20%" in text


def test_storyboard_template_forbids_text_in_frame():
    text = render("storyboard")

    assert "文字" in text
    assert "贴边" in text
    assert "外貌" in text


def test_storyboard_template_is_vertical_video():
    text = render("storyboard")

    assert "9:16" in text
    assert "60" in text and "90" in text


def test_episode_template_limits_dialogue_length():
    text = render("episode")

    assert "20" in text
    assert "对白" in text


def test_episode_template_requires_emotion():
    text = render("episode")

    assert "emotion" in text
