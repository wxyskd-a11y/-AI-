"""Storyboard splitting: script -> shot list -> ``shots`` table.

The provider returns a shot list validated against :class:`StoryboardOut`; then
:func:`app.rules.finalize_shots` enforces the editorial caps (shot count, high
ratio, render mode, tag hygiene) before anything is written.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from sqlalchemy import Engine, delete, select, update

from app.models.script import Shot, StoryboardOut, UsageModel
from app.models.tables import episodes, projects, shots, utcnow
from app.project_config import prompt_settings, shot_count_range
from app.providers.llm.base import LLMProvider
from app.rules import finalize_shots, high_limit, validate_storyboard_shape
from app.services import fx_library, prompts
from app.services.media_coordination import require_no_render, require_no_video
from app.services.schema_hint import build_schema_hint
from app.services.script_service import (
    NotFound,
    _required_literals,
    get_characters,
    get_episode,
    get_project,
)


class ScriptReviewRequired(Exception):
    """Raised when storyboard splitting requires human script approval first."""


def _storyboard_literal_checker(
    literals: list[str],
    base: Callable[[StoryboardOut], None],
) -> Callable[[StoryboardOut], None]:
    if not literals:
        return base

    def check(out: StoryboardOut) -> None:
        base(out)
        lines = [line.text for shot in out.shots for line in shot.dialogue]
        missing = [lit for lit in literals if not any(lit in text for text in lines)]
        if missing:
            joined = "、".join(f"「{item}」" for item in missing)
            raise ValueError(
                f"分镜 dialogue 里丢失了必须逐字保留的热梗/台词 {joined}。"
                "拆镜时必须原样保留剧本台词里的这些字样，不得删减、改写或替换成同义词。"
            )

    return check


@dataclass
class StoryboardOutcome:
    episode_id: UUID
    shots: list[Shot]
    usage: UsageModel
    attempts: int
    warnings: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)


def _stats(shot_list: list[Shot]) -> dict:
    total = len(shot_list)
    high_count = sum(1 for shot in shot_list if shot.importance.value == "high")
    render_modes: dict[str, int] = {}
    motion_presets: dict[str, int] = {}
    for shot in shot_list:
        render_modes[shot.render_mode.value] = render_modes.get(shot.render_mode.value, 0) + 1
        motion_presets[shot.motion_preset.value] = (
            motion_presets.get(shot.motion_preset.value, 0) + 1
        )
    return {
        "shot_count": total,
        "high_count": high_count,
        "high_ratio": round(high_count / total, 4) if total else 0.0,
        "render_modes": render_modes,
        "motion_presets": motion_presets,
    }


def split_storyboard(
    engine: Engine,
    provider: LLMProvider,
    episode_id: UUID,
    *,
    require_approved: bool = False,
    library_dir: str = "/data/library",
) -> StoryboardOutcome:
    episode = get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    if not episode.get("script_json"):
        raise ValueError(f"第 {episode['episode_no']} 集还没有剧本，请先调用 /script/episode")
    if require_approved and (episode.get("script_review_status") or "pending") != "approved":
        raise ScriptReviewRequired(
            f"第 {episode['episode_no']} 集剧本尚未通过人工审查与改写，"
            f"请先打开 /script-review?episode_id={episode_id} 审改并点击通过"
        )

    project = get_project(engine, episode["project_id"])
    if project is None:  # pragma: no cover - FK guarantees this
        raise NotFound(f"项目不存在：{episode['project_id']}")

    cast = get_characters(engine, episode["project_id"])
    duration = project["target_duration_sec"]
    _, shot_max = shot_count_range(duration)
    render_style = project.get("render_style") or "full_image"
    template = "storyboard_puppet" if render_style == "puppet" else "storyboard"
    local_lib = fx_library.list_local_library(library_dir)
    available_fx = "、".join(local_lib["fx"]) if local_lib["fx"] else "无（请留空）"
    all_props = sorted(set(fx_library.BUILTIN_PROPS) | set(local_lib["props"]))
    available_props = "、".join(all_props)
    prompt = prompts.render(
        template,
        DRAMA_TITLE=project["title"],
        EPISODE_NO=episode["episode_no"],
        CHARACTERS=prompts.characters_block(cast),
        SCRIPT_JSON=episode["script_json"],
        MAX_HIGH=high_limit(shot_max),
        AVAILABLE_CUSTOM_FX=available_fx,
        AVAILABLE_PROPS=available_props,
        **prompt_settings(project["aspect_ratio"], duration),
        SHOT_SIZES=", ".join(
            [
                "extreme_wide",
                "wide",
                "full",
                "medium",
                "medium_close",
                "close_up",
                "extreme_close_up",
            ]
        ),
        MOTION_PRESETS=", ".join(
            [
                "push_in",
                "pull_out",
                "pan_left",
                "pan_right",
                "tilt_up",
                "tilt_down",
                "shake",
                "static",
            ]
        ),
        SHOT_SCHEMA=build_schema_hint(StoryboardOut),
    )

    result = provider.chat_json(
        prompt,
        StoryboardOut,
        system=prompts.system_prompt(),
        temperature=0.6,
        max_tokens=max(12000, shot_max * 650),
        purpose="storyboard",
        meta={"episode_id": str(episode_id)},
        validator=_storyboard_literal_checker(
            _required_literals(project.get("style_notes")),
            lambda out: validate_storyboard_shape(out, duration),
        ),
    )

    raw_shots: StoryboardOut = result.data  # type: ignore[assignment]
    final = finalize_shots(raw_shots, duration, render_style=render_style)
    warnings = list(final.warnings)

    stamp = utcnow()
    rows = []
    for shot in final.shots:
        rows.append(
            {
                "id": uuid4(),
                "episode_id": episode_id,
                "shot_no": shot.shot_no,
                "scene": shot.scene,
                "shot_size": shot.shot_size.value,
                "camera_move": shot.camera_move,
                "visual_prompt": shot.visual_prompt,
                "dialogue_json": [
                    line.model_dump(mode="json", exclude_none=True) for line in shot.dialogue
                ],
                "narration": shot.narration or None,
                "importance": shot.importance.value,
                "render_mode": shot.render_mode.value,
                "motion_preset": shot.motion_preset.value,
                "status": "pending",
                "retry_count": 0,
                "upgrade_reason": shot.upgrade_reason,
                "tags": list(shot.tags),
                "shot_type": shot.shot_type or render_style,
                "background_key": shot.background,
                "layers_json": [layer.model_dump(mode="json") for layer in shot.layers],
                "transition_in": shot.transition_in,
                "overlay": shot.overlay or "none",
                "sfx_json": list(shot.sfx),
                "props_json": [prop.model_dump(mode="json") for prop in shot.props],
                "created_at": stamp,
                "updated_at": stamp,
            }
        )

    with engine.begin() as connection:
        connection.execute(
            select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one()
        require_no_render(connection, episode_id)
        require_no_video(connection, episode_id)
        connection.execute(delete(shots).where(shots.c.episode_id == episode_id))
        if rows:
            connection.execute(shots.insert(), rows)
        connection.execute(
            update(episodes)
            .where(episodes.c.id == episode_id)
            .values(status="storyboarded", updated_at=stamp)
        )
        connection.execute(
            update(projects)
            .where(projects.c.id == episode["project_id"])
            .values(status="storyboarded", updated_at=stamp)
        )

    stats = _stats(final.shots)
    stats["downgraded_shots"] = final.downgraded
    return StoryboardOutcome(
        episode_id=episode_id,
        shots=final.shots,
        usage=result.usage.as_model(),
        attempts=result.attempts,
        warnings=warnings,
        stats=stats,
    )


def list_shots(engine: Engine, episode_id: UUID) -> list[dict]:
    with engine.connect() as connection:
        rows = (
            connection.execute(
                select(shots).where(shots.c.episode_id == episode_id).order_by(shots.c.shot_no)
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]


__all__ = ["StoryboardOutcome", "list_shots", "split_storyboard"]
