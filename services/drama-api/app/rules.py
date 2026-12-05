"""Business rules for the script/storyboard pipeline.

The pydantic models cover shape (字段存在、类型、枚举)；these rules cover the
editorial constraints that a schema cannot express: how many shots an episode
needs, how much of it may be "high importance", and how many tags a shot may
carry so downstream retrieval stays useful.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import floor

from app.models.script import (
    CharacterLayer,
    EpisodeScript,
    Expression,
    Importance,
    OutlineOut,
    RenderMode,
    Shot,
    StoryboardOut,
    expression_for,
)
from app.project_config import DEFAULT_DURATION_SEC, RenderStyle, shot_count_range

HIGH_RATIO_CAP = 0.20
MAX_TAGS = 4
MAX_PUPPET_LAYERS = 3
DIALOGUE_SOFT_LIMIT = 20


class BusinessRuleError(ValueError):
    """A reply that parses but breaks the editorial rules — retried like a schema error."""


def high_limit(total: int) -> int:
    """How many high-importance shots an episode of ``total`` shots may have."""
    if total <= 0:
        return 0
    return floor(total * HIGH_RATIO_CAP + 1e-9)


# --------------------------------------------------------------------------- #
# Validators (raise -> the provider retries with the reason in the prompt)
# --------------------------------------------------------------------------- #


def validate_outline(out: OutlineOut, episode_count: int) -> None:
    if len(out.episodes) != episode_count:
        raise BusinessRuleError(f"需要 {episode_count} 集，实际返回 {len(out.episodes)} 集")
    numbers = [item.episode_no for item in out.episodes]
    if numbers != list(range(1, episode_count + 1)):
        raise BusinessRuleError(f"episode_no 必须从 1 连续编号到 {episode_count}，实际为 {numbers}")
    names = [item.name for item in out.characters]
    if len(names) != len(set(names)):
        raise BusinessRuleError("角色名重复")


def validate_script(script: EpisodeScript) -> None:
    if len(script.scenes) < 2:
        raise BusinessRuleError("至少需要 2 个场景")
    numbers = [scene.scene_no for scene in script.scenes]
    if numbers != list(range(1, len(script.scenes) + 1)):
        raise BusinessRuleError(f"scene_no 必须从 1 连续编号，实际为 {numbers}")
    for scene in script.scenes:
        if not any(beat.type == "dialogue" for beat in scene.beats):
            raise BusinessRuleError(f"场景 {scene.scene_no} 至少要有一句对白")
        if not any(beat.type == "action" for beat in scene.beats):
            raise BusinessRuleError(f"场景 {scene.scene_no} 至少要有一条动作描述")


def validate_storyboard_shape(
    out: StoryboardOut, target_duration_sec: int = DEFAULT_DURATION_SEC
) -> None:
    shot_min, shot_max = shot_count_range(target_duration_sec)
    total = len(out.shots)
    if total < shot_min:
        raise BusinessRuleError(f"镜头数不足，需要至少 {shot_min} 个，实际 {total} 个")
    if total > shot_max * 2:
        raise BusinessRuleError(
            f"镜头数过多，最多 {shot_max} 个（可略多以便截断），实际 {total} 个"
        )
    numbers = [shot.shot_no for shot in out.shots]
    if len(numbers) != len(set(numbers)):
        raise BusinessRuleError("shot_no 有重复")


# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #


@dataclass
class FinalizeResult:
    shots: list[Shot]
    warnings: list[str] = field(default_factory=list)
    downgraded: list[int] = field(default_factory=list)


def _normalize_puppet_layers(layers: list[CharacterLayer]) -> list[CharacterLayer]:
    seen: set[str] = set()
    cleaned: list[CharacterLayer] = []
    for layer in layers:
        if layer.character in seen:
            continue
        seen.add(layer.character)
        if layer.view == "back" and layer.position not in ("fg_left", "fg_right"):
            pos = "fg_right" if layer.position == "right" else "fg_left"
            layer = layer.model_copy(update={"position": pos})
        cleaned.append(layer)
        if len(cleaned) >= MAX_PUPPET_LAYERS:
            break
    return cleaned


def finalize_shots(
    out: StoryboardOut,
    target_duration_sec: int = DEFAULT_DURATION_SEC,
    render_style: RenderStyle = "full_image",
) -> FinalizeResult:
    """Enforce shot count, high ratio, render mode and tag hygiene."""
    warnings: list[str] = []
    shots = sorted(out.shots, key=lambda item: item.shot_no)
    _, shot_max = shot_count_range(target_duration_sec)

    if len(shots) > shot_max:
        dropped = len(shots) - shot_max
        shots = shots[:shot_max]
        warnings.append(f"模型返回 {shot_max + dropped} 个镜头，按剧情顺序保留前 {shot_max} 个")

    shots = [
        shot.model_copy(update={"shot_no": index}) for index, shot in enumerate(shots, start=1)
    ]

    limit = high_limit(len(shots))
    high_positions = [
        index for index, shot in enumerate(shots) if shot.importance == Importance.high
    ]
    downgraded: list[int] = []
    if len(high_positions) > limit:
        keep = set(high_positions[:limit])
        reason = f"high 镜头超过本集上限 {limit} 个（{int(HIGH_RATIO_CAP * 100)}%），自动降级"
        for position, shot in enumerate(shots):
            if shot.importance == Importance.high and position not in keep:
                shots[position] = shot.model_copy(
                    update={
                        "importance": Importance.mid,
                        "render_mode": RenderMode.still_motion,
                        "upgrade_reason": reason,
                    }
                )
                downgraded.append(shots[position].shot_no)
        percent = int(HIGH_RATIO_CAP * 100)
        warnings.append(
            f"{len(high_positions)} 个 high 镜头超过上限 {limit} 个（{percent}%），已将第 "
            + "、".join(str(item) for item in downgraded)
            + " 个镜头降级为 mid"
        )

    for position, shot in enumerate(shots):
        updates: dict[str, object] = {}
        if shot.importance != Importance.high and shot.render_mode != RenderMode.still_motion:
            updates["render_mode"] = RenderMode.still_motion
        tags = list(dict.fromkeys(tag.strip() for tag in shot.tags if tag and tag.strip()))
        if len(tags) > MAX_TAGS:
            tags = tags[:MAX_TAGS]
        if tags != shot.tags:
            updates["tags"] = tags

        effective_type = shot.shot_type or render_style
        if shot.shot_type != effective_type:
            updates["shot_type"] = effective_type
        effective_overlay = (
            shot.overlay
            if shot.overlay is not None
            else ("halftone" if effective_type == "puppet" else "none")
        )
        if shot.overlay != effective_overlay:
            updates["overlay"] = effective_overlay
        if effective_type == "puppet":
            if not shot.background:
                updates["background"] = shot.scene
            layers = _normalize_puppet_layers(shot.layers)
            if layers != shot.layers:
                updates["layers"] = layers
            if shot.dialogue:
                new_dialogue = []
                changed = False
                for line in shot.dialogue:
                    if line.expression is None:
                        inferred = Expression(expression_for(line.emotion) or "neutral")
                        new_dialogue.append(line.model_copy(update={"expression": inferred}))
                        changed = True
                    else:
                        new_dialogue.append(line)
                if changed:
                    updates["dialogue"] = new_dialogue

        if updates:
            shots[position] = shot.model_copy(update=updates)

    return FinalizeResult(shots=shots, warnings=warnings, downgraded=downgraded)


def dialogue_length_warnings(script: EpisodeScript, limit: int = DIALOGUE_SOFT_LIMIT) -> list[str]:
    """Soft hint: long lines are allowed but slow down dialogue pacing."""
    long_lines: list[str] = []
    for scene in script.scenes:
        for beat in scene.beats:
            if beat.type == "dialogue" and len(beat.text) > limit:
                long_lines.append(beat.text)
    if not long_lines:
        return []
    sample = "、".join(f"“{text}”" for text in long_lines[:3])
    extra = f" 等 {len(long_lines)} 句" if len(long_lines) > 3 else ""
    return [f"有超过 {limit} 字的对白：{sample}{extra}，成片节奏会偏慢"]


__all__ = [
    "BusinessRuleError",
    "DIALOGUE_SOFT_LIMIT",
    "FinalizeResult",
    "HIGH_RATIO_CAP",
    "MAX_TAGS",
    "dialogue_length_warnings",
    "finalize_shots",
    "high_limit",
    "validate_outline",
    "validate_script",
    "validate_storyboard_shape",
]
