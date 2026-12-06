"""Outline and episode-script generation.

Both functions follow the same shape: persist a placeholder row (so a failure
leaves a visible, retryable record), render the prompt, ask the provider for a
validated object, then write the result inside one transaction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID, uuid4

from sqlalchemy import Engine, delete, select, update

from app.models.script import (
    Character,
    EpisodeScript,
    OutlineOut,
    OutlineRequest,
    UsageModel,
)
from app.models.tables import characters, episodes, projects, utcnow
from app.project_config import prompt_settings, scene_count_range
from app.providers.llm.base import LLMError, LLMProvider
from app.rules import (
    BusinessRuleError,
    dialogue_length_warnings,
    validate_outline,
    validate_script,
)
from app.services import prompts
from app.services.schema_hint import build_schema_hint

CHARACTER_MIN = 3
CHARACTER_MAX = 6
SCENE_MIN = 3
SCENE_MAX = 5
ARKNIGHTS_FAN_GUIDANCE = (
    "【明日方舟二创约束】本剧为《明日方舟》非官方同人二创，立足罗德岛/泰拉世界观。"
    "角色名必须直接使用 PRTS 官方中文干员代号（如阿米娅、能天使、德克萨斯、凯尔希、拉普兰德等），"
    "严格贴合原著人设、口癖与彼此称呼，避免 OOC；剧情必须原创构思，禁止套用旧模板或照搬主线原台词；"
    "场景地点尽量复用 1～3 个稳定名称，便于匹配 PRTS AVG 剧情背景。"
)


def _with_fan_guidance(content_mode: str | None, style_notes: str | None) -> str:
    base = (style_notes or "").strip()
    if content_mode != "fan":
        return base or "（无）"
    if not base:
        return ARKNIGHTS_FAN_GUIDANCE
    return f"{base}\n{ARKNIGHTS_FAN_GUIDANCE}"


class NotFound(Exception):
    """Requested project / episode does not exist."""


@dataclass
class OutlineOutcome:
    project_id: UUID
    outline: OutlineOut
    usage: UsageModel
    attempts: int
    warnings: list[str] = field(default_factory=list)
    episode_ids: dict[int, UUID] = field(default_factory=dict)


@dataclass
class EpisodeOutcome:
    episode_id: UUID
    episode_no: int
    script: EpisodeScript
    usage: UsageModel
    attempts: int
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Read helpers
# --------------------------------------------------------------------------- #


def get_project(engine: Engine, project_id: UUID) -> dict | None:
    with engine.connect() as connection:
        row = (
            connection.execute(select(projects).where(projects.c.id == project_id))
            .mappings()
            .first()
        )
        return dict(row) if row else None


def get_episode(engine: Engine, episode_id: UUID) -> dict | None:
    with engine.connect() as connection:
        row = (
            connection.execute(select(episodes).where(episodes.c.id == episode_id))
            .mappings()
            .first()
        )
        return dict(row) if row else None


def get_characters(engine: Engine, project_id: UUID) -> list[dict]:
    with engine.connect() as connection:
        rows = (
            connection.execute(
                select(characters)
                .where(characters.c.project_id == project_id)
                .order_by(characters.c.created_at)
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]


def _previous_episode(engine: Engine, project_id: UUID, episode_no: int) -> dict | None:
    if episode_no <= 1:
        return None
    with engine.connect() as connection:
        row = (
            connection.execute(
                select(episodes).where(
                    episodes.c.project_id == project_id,
                    episodes.c.episode_no == episode_no - 1,
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None


# --------------------------------------------------------------------------- #
# Outline
# --------------------------------------------------------------------------- #


def create_outline(
    engine: Engine, provider: LLMProvider, request: OutlineRequest
) -> OutlineOutcome:
    project_id = uuid4()
    now = utcnow()
    with engine.begin() as connection:
        connection.execute(
            projects.insert().values(
                id=project_id,
                title=request.title or "未命名短剧",
                genre=request.genre,
                premise=request.premise,
                episode_count=request.episode_count,
                style_notes=request.style_notes,
                aspect_ratio=request.aspect_ratio,
                target_duration_sec=request.target_duration_sec,
                content_mode=request.content_mode,
                render_style=request.render_style,
                output_resolution=request.output_resolution,
                script_format=request.script_format,
                status="outlining",
                created_at=now,
                updated_at=now,
            )
        )

    template = "outline_skit" if request.script_format == "skit" else "outline"
    prompt = prompts.render(
        template,
        TITLE_HINT=request.title or "（空，请自拟）",
        GENRE=request.genre,
        PREMISE=request.premise,
        EPISODE_COUNT=request.episode_count,
        STYLE_NOTES=_with_fan_guidance(request.content_mode, request.style_notes),
        CHARACTER_MIN=CHARACTER_MIN,
        CHARACTER_MAX=CHARACTER_MAX,
        OUTLINE_SCHEMA=build_schema_hint(OutlineOut),
        **prompt_settings(request.aspect_ratio, request.target_duration_sec),
    )

    try:
        result = provider.chat_json(
            prompt,
            OutlineOut,
            system=prompts.system_prompt(),
            temperature=0.8,
            max_tokens=8000,
            purpose="outline",
            meta={"project_id": str(project_id)},
            validator=lambda out: validate_outline(out, request.episode_count),
        )
    except LLMError:
        with engine.begin() as connection:
            connection.execute(
                update(projects)
                .where(projects.c.id == project_id)
                .values(status="outline_failed", updated_at=utcnow())
            )
        raise

    outline: OutlineOut = result.data  # type: ignore[assignment]
    warnings: list[str] = []
    if request.title and outline.drama_title != request.title:
        warnings.append(f"模型拟的剧名与用户给定的不同，采用模型版：{outline.drama_title}")

    episode_ids: dict[int, UUID] = {}
    with engine.begin() as connection:
        connection.execute(
            update(projects)
            .where(projects.c.id == project_id)
            .values(
                title=outline.drama_title,
                logline=outline.logline,
                status="outlined",
                updated_at=utcnow(),
            )
        )
        connection.execute(delete(characters).where(characters.c.project_id == project_id))
        connection.execute(delete(episodes).where(episodes.c.project_id == project_id))

        stamp = utcnow()
        connection.execute(
            characters.insert(),
            [
                {
                    "id": uuid4(),
                    "project_id": project_id,
                    "name": item.name,
                    "role": item.role,
                    "personality": item.personality,
                    "appearance_prompt": item.appearance_prompt,
                    "created_at": stamp,
                    "updated_at": stamp,
                }
                for item in outline.characters
            ],
        )
        rows = []
        for plan in outline.episodes:
            episode_id = uuid4()
            episode_ids[plan.episode_no] = episode_id
            rows.append(
                {
                    "id": episode_id,
                    "project_id": project_id,
                    "episode_no": plan.episode_no,
                    "title": plan.title,
                    "summary": plan.summary,
                    "end_hook": plan.end_hook,
                    "status": "draft",
                    "created_at": stamp,
                    "updated_at": stamp,
                }
            )
        connection.execute(episodes.insert(), rows)

    return OutlineOutcome(
        project_id=project_id,
        outline=outline,
        usage=result.usage.as_model(),
        attempts=result.attempts,
        warnings=warnings,
        episode_ids=episode_ids,
    )


# --------------------------------------------------------------------------- #
# Episode script
# --------------------------------------------------------------------------- #


def generate_episode_script(
    engine: Engine, provider: LLMProvider, episode_id: UUID
) -> EpisodeOutcome:
    episode = get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    project = get_project(engine, episode["project_id"])
    if project is None:  # pragma: no cover - FK guarantees this
        raise NotFound(f"项目不存在：{episode['project_id']}")

    cast = get_characters(engine, episode["project_id"])
    if not cast:
        raise NotFound(f"项目 {project['id']} 还没有角色，请先生成大纲")

    previous = _previous_episode(engine, episode["project_id"], episode["episode_no"])
    recap = ""
    if previous:
        recap = f"第 {previous['episode_no']} 集《{previous['title']}》：{previous['summary']}"

    template = "episode_skit" if project.get("script_format") == "skit" else "episode"
    target_duration = int(project["target_duration_sec"])
    scene_min, scene_max = scene_count_range(target_duration)
    prompt = prompts.render(
        template,
        DRAMA_TITLE=project["title"],
        GENRE=project["genre"] or "都市",
        LOGLINE=project["logline"] or "",
        EPISODE_NO=episode["episode_no"],
        EPISODE_TITLE=episode["title"] or "",
        EPISODE_SUMMARY=episode["summary"] or "",
        END_HOOK=episode["end_hook"] or "",
        PREV_RECAP=recap or "（这是第一集，没有上一集）",
        CHARACTERS=prompts.characters_block(cast),
        SCENE_MIN=scene_min,
        SCENE_MAX=scene_max,
        EPISODE_SCHEMA=build_schema_hint(EpisodeScript),
        **prompt_settings(project["aspect_ratio"], target_duration),
    )

    system_text = prompts.system_prompt()
    if project.get("content_mode") == "fan":
        system_text = f"{system_text}\n\n{ARKNIGHTS_FAN_GUIDANCE}"

    episode_max_tokens = max(8000, min(24000, target_duration * 75))
    result = provider.chat_json(
        prompt,
        EpisodeScript,
        system=system_text,
        temperature=0.8,
        max_tokens=episode_max_tokens,
        purpose="episode",
        meta={"episode_id": str(episode_id)},
        validator=validate_script,
    )

    script: EpisodeScript = result.data  # type: ignore[assignment]
    if script.episode_no != episode["episode_no"]:
        script = script.model_copy(update={"episode_no": episode["episode_no"]})

    payload = script.model_dump(mode="json")
    with engine.begin() as connection:
        connection.execute(
            update(episodes)
            .where(episodes.c.id == episode_id)
            .values(script_json=payload, status="scripted", updated_at=utcnow())
        )
        connection.execute(
            update(projects)
            .where(projects.c.id == episode["project_id"])
            .values(status="scripted", updated_at=utcnow())
        )

    warnings = dialogue_length_warnings(script)
    return EpisodeOutcome(
        episode_id=episode_id,
        episode_no=episode["episode_no"],
        script=script,
        usage=result.usage.as_model(),
        attempts=result.attempts,
        warnings=warnings,
    )


def _character_models(cast: list[dict]) -> list[Character]:
    return [
        Character(
            name=row["name"],
            role=row.get("role") or "角色",
            appearance_prompt=row.get("appearance_prompt") or "",
            personality=row.get("personality") or "",
        )
        for row in cast
    ]


__all__ = [
    "BusinessRuleError",
    "CHARACTER_MAX",
    "CHARACTER_MIN",
    "EpisodeOutcome",
    "NotFound",
    "OutlineOutcome",
    "SCENE_MAX",
    "SCENE_MIN",
    "create_outline",
    "generate_episode_script",
    "get_characters",
    "get_episode",
    "get_project",
]
