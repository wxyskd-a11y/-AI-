"""Outline and episode-script generation.

Both functions follow the same shape: persist a placeholder row (so a failure
leaves a visible, retryable record), render the prompt, ask the provider for a
validated object, then write the result inside one transaction.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from sqlalchemy import Engine, delete, select, update

from app.models.script import (
    Character,
    EpisodeScript,
    EpisodeScriptViewResponse,
    OutlineOut,
    OutlineRequest,
    Scene,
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
from app.services.media_coordination import require_no_render, require_no_video
from app.services.schema_hint import build_schema_hint

CHARACTER_MIN = 3
CHARACTER_MAX = 6
SCENE_MIN = 4
SCENE_MAX = 7

#: Fragments wrapped in 「」 inside style_notes must appear verbatim in dialogue.
_QUOTED = re.compile(r"「([^」]{2,40})」")

ARKNIGHTS_FAN_GUIDANCE = (
    "【明日方舟二创约束】本剧为《明日方舟》非官方同人二创，立足罗德岛/泰拉世界观。"
    "角色名必须直接使用 PRTS 官方中文干员代号（如阿米娅、能天使、德克萨斯、凯尔希、"
    "拉普兰德、莫菲丝、爱丽丝、煌等），"
    "严格贴合原著人设、口癖与彼此称呼，避免 OOC；剧情必须原创构思，禁止套用旧模板或照搬主线原台词；"
    "场景地点尽量复用 1～3 个稳定名称，便于匹配 PRTS AVG 剧情背景。"
    "【口吻要求】每个角色要有固定的说话法：句长、自称、对搭档的称呼、口头禅都要能区分，遮住说话人也认得出是谁；"
    "对白要像活人——允许答非所问、说反话、话说到一半改口，不要把动机或心理活动直接说出口。"
    "【包袱要求】笑点必须长在人物性格上：天然呆按自己那套自洽但跑偏的逻辑认真推理，吐槽役一句到位不啰嗦；"
    "网络热词一集最多两个，且只给特定角色说；不要用玩家视角吐槽（“这游戏真难”“策划出来”），一秒出戏。"
    "【禁止】不要编造新的源石/矿石病设定，不要改变角色既定立场与命运走向；"
    "禁用「嘴角勾起一抹弧度」「眼中闪过一丝复杂」「空气仿佛凝固」「心中五味杂陈」这类套话，出现即重写。"
)


def _with_fan_guidance(content_mode: str | None, style_notes: str | None) -> str:
    base = (style_notes or "").strip()
    if content_mode != "fan":
        return base or "（无）"
    if not base:
        return ARKNIGHTS_FAN_GUIDANCE
    return f"{base}\n{ARKNIGHTS_FAN_GUIDANCE}"


def _required_literals(style_notes: str | None) -> list[str]:
    """Fragments wrapped in 「」 must appear verbatim in a dialogue line.

    Style notes are prose: a model reads "make sure line X happens" as a
    suggestion and paraphrases. Pulling the quoted fragment out and checking
    it mechanically is the only reliable way to keep a specific meme wording.
    """
    seen: list[str] = []
    for match in _QUOTED.findall(style_notes or ""):
        literal = match.strip()
        if literal and literal not in seen:
            seen.append(literal)
    return seen


def _literal_checker(
    literals: list[str],
    base: Callable[[EpisodeScript], None],
) -> Callable[[EpisodeScript], None]:
    if not literals:
        return base

    def check(script: EpisodeScript) -> None:
        base(script)
        dialogue = [
            beat.text for scene in script.scenes for beat in scene.beats if beat.type == "dialogue"
        ]
        missing = [literal for literal in literals if not any(literal in text for text in dialogue)]
        if missing:
            joined = "、".join(f"「{item}」" for item in missing)
            raise ValueError(
                f"台词里没有出现必须原样照抄的素材 {joined}。"
                "这些字样一个字都不能改写、不能只写进 summary，"
                "必须让某个角色在 dialogue 的 text 里把它完整说出来（标点和数字写法保持一致）。"
            )

    return check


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
        STYLE_NOTES=(project.get("style_notes") or "").strip()
        or "（本期没有额外要求，按正常节奏写）",
        DIALOGUE_MIN_CHARS=max(200, int(target_duration * 3.0)),
        **prompt_settings(project["aspect_ratio"], target_duration),
    )

    system_text = prompts.system_prompt()
    if project.get("content_mode") == "fan":
        system_text = f"{system_text}\n\n{ARKNIGHTS_FAN_GUIDANCE}"

    episode_max_tokens = max(16000, min(24000, target_duration * 90))
    result = provider.chat_json(
        prompt,
        EpisodeScript,
        system=system_text,
        temperature=0.8,
        max_tokens=episode_max_tokens,
        purpose="episode",
        meta={"episode_id": str(episode_id)},
        validator=_literal_checker(_required_literals(project.get("style_notes")), validate_script),
    )

    script: EpisodeScript = result.data  # type: ignore[assignment]
    if script.episode_no != episode["episode_no"]:
        script = script.model_copy(update={"episode_no": episode["episode_no"]})

    payload = script.model_dump(mode="json")
    with engine.begin() as connection:
        connection.execute(
            update(episodes)
            .where(episodes.c.id == episode_id)
            .values(
                script_json=payload,
                script_review_status="pending",
                script_approved_at=None,
                status="scripted",
                updated_at=utcnow(),
            )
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


def _build_script_view(project: dict, episode: dict, cast: list[dict]) -> EpisodeScriptViewResponse:
    raw = episode.get("script_json") or {}
    scenes = [Scene.model_validate(item) for item in (raw.get("scenes") or [])]
    approved_at = episode.get("script_approved_at")
    return EpisodeScriptViewResponse(
        episode_id=episode["id"],
        project_id=project["id"],
        drama_title=project["title"],
        episode_no=int(episode["episode_no"]),
        episode_title=episode.get("title") or "",
        status=episode["status"],
        script_review_status=episode.get("script_review_status") or "pending",
        script_review_notes=episode.get("script_review_notes"),
        script_approved_at=approved_at.isoformat() if approved_at else None,
        characters=[row["name"] for row in cast],
        scenes=scenes,
        review_url=f"/script-review?episode_id={episode['id']}",
    )


def get_episode_script_view(engine: Engine, episode_id: UUID) -> EpisodeScriptViewResponse:
    episode = get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    project = get_project(engine, episode["project_id"])
    if project is None:
        raise NotFound(f"项目不存在：{episode['project_id']}")
    cast = get_characters(engine, project["id"])
    return _build_script_view(project, episode, cast)


def update_episode_script(
    engine: Engine,
    episode_id: UUID,
    scenes: list[Scene],
    *,
    review_notes: str | None = None,
    approve: bool = True,
) -> EpisodeScriptViewResponse:
    episode = get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    project = get_project(engine, episode["project_id"])
    if project is None:
        raise NotFound(f"项目不存在：{episode['project_id']}")

    normalized_scenes = [
        sc.model_copy(update={"scene_no": idx + 1}) for idx, sc in enumerate(scenes)
    ]
    script = EpisodeScript(episode_no=int(episode["episode_no"]), scenes=normalized_scenes)
    payload = script.model_dump(mode="json")
    stamp = utcnow()
    review_status = "approved" if approve else "pending"
    approved_at = stamp if approve else None

    with engine.begin() as connection:
        connection.execute(
            select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one()
        require_no_render(connection, episode_id)
        require_no_video(connection, episode_id)
        updated = (
            connection.execute(
                update(episodes)
                .where(episodes.c.id == episode_id)
                .values(
                    script_json=payload,
                    script_review_status=review_status,
                    script_review_notes=review_notes,
                    script_approved_at=approved_at,
                    status="scripted" if episode["status"] == "draft" else episode["status"],
                    updated_at=stamp,
                )
                .returning(episodes)
            )
            .mappings()
            .one()
        )
    cast = get_characters(engine, project["id"])
    return _build_script_view(project, dict(updated), cast)


def approve_episode_script(
    engine: Engine, episode_id: UUID, *, review_notes: str | None = None
) -> EpisodeScriptViewResponse:
    episode = get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    if not episode.get("script_json"):
        raise ValueError("该剧集尚未生成剧本，请先调用 /script/episode")
    project = get_project(engine, episode["project_id"])
    if project is None:
        raise NotFound(f"项目不存在：{episode['project_id']}")
    stamp = utcnow()
    with engine.begin() as connection:
        values: dict[str, object] = {
            "script_review_status": "approved",
            "script_approved_at": stamp,
            "updated_at": stamp,
        }
        if review_notes is not None:
            values["script_review_notes"] = review_notes
        updated = (
            connection.execute(
                update(episodes)
                .where(episodes.c.id == episode_id)
                .values(**values)
                .returning(episodes)
            )
            .mappings()
            .one()
        )
    cast = get_characters(engine, project["id"])
    return _build_script_view(project, dict(updated), cast)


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
    "_literal_checker",
    "_required_literals",
    "create_outline",
    "generate_episode_script",
    "get_characters",
    "get_episode",
    "get_project",
]
