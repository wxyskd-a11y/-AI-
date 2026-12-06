"""Storyboard endpoint plus read-only project / episode views."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request

from app.models.http import ErrorResponse
from app.models.script import (
    EpisodeShotsResponse,
    ShotRead,
    StoryboardResponse,
    StoryboardSplitRequest,
    StoryboardStats,
)
from app.providers.llm.base import LLMExhaustedError
from app.services import script_service, storyboard_service
from app.services.media_coordination import EpisodeBusy
from app.services.script_service import NotFound
from app.services.storyboard_service import ScriptReviewRequired

router = APIRouter(tags=["storyboard"])


def _engine(request: Request):
    return request.app.state.engine


def _storyboard_provider(request: Request):
    state = request.app.state
    base = state.provider
    initial = getattr(state, "_initial_provider", None)
    stage = getattr(state, "storyboard_provider", None)
    if initial is not None and base is not initial:
        initial_stages = getattr(state, "_initial_stage_providers", {})
        if stage is None or stage is initial_stages.get("storyboard_provider"):
            return base
    return stage or base


@router.post(
    "/storyboard/split",
    response_model=StoryboardResponse,
    summary="把一集剧本拆成分镜表",
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        502: {"model": ErrorResponse},
    },
)
def split_storyboard(payload: StoryboardSplitRequest, request: Request) -> StoryboardResponse:
    settings = getattr(request.app.state, "settings", None)
    require_approved = payload.require_approved or bool(
        getattr(settings, "require_script_approval", False)
    )
    library_dir = getattr(settings, "asset_library_dir", "/data/library")
    try:
        outcome = storyboard_service.split_storyboard(
            _engine(request),
            _storyboard_provider(request),
            payload.episode_id,
            require_approved=require_approved,
            library_dir=library_dir,
        )
    except NotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)}
        ) from exc
    except ScriptReviewRequired as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "SCRIPT_REVIEW_REQUIRED", "message": str(exc)},
        ) from exc
    except EpisodeBusy as exc:
        raise HTTPException(409, detail={"code": "EPISODE_BUSY", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "INVALID_REQUEST", "message": str(exc)}
        ) from exc
    except LLMExhaustedError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "LLM_EXHAUSTED",
                "message": f"分镜生成失败（重试 {exc.attempts} 次）：{exc.last_error}",
            },
        ) from exc

    return StoryboardResponse(
        episode_id=outcome.episode_id,
        shots=outcome.shots,
        stats=StoryboardStats(**outcome.stats),
        usage=outcome.usage,
        attempts=outcome.attempts,
        warnings=outcome.warnings,
    )


@router.get(
    "/projects/{project_id}",
    summary="查看项目及其角色、分集状态",
    responses={404: {"model": ErrorResponse}},
)
def read_project(project_id: UUID, request: Request) -> dict:
    engine = _engine(request)
    project = script_service.get_project(engine, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "项目不存在"})
    cast = script_service.get_characters(engine, project_id)
    with engine.connect() as connection:
        from sqlalchemy import select

        from app.models.tables import episodes as episodes_table

        episode_rows = (
            connection.execute(
                select(episodes_table)
                .where(episodes_table.c.project_id == project_id)
                .order_by(episodes_table.c.episode_no)
            )
            .mappings()
            .all()
        )
    return {
        "project": {
            "id": str(project["id"]),
            "aspect_ratio": project["aspect_ratio"],
            "target_duration_sec": project["target_duration_sec"],
            "content_mode": project["content_mode"],
            "render_style": project.get("render_style") or "full_image",
            "output_resolution": project.get("output_resolution") or "720p",
            "script_format": project.get("script_format") or "serial",
            "style_ref_url": project.get("style_ref_url"),
            "bgm_url": project.get("bgm_url"),
            "bgm_volume": float(
                project.get("bgm_volume") if project.get("bgm_volume") is not None else 0.20
            ),
            "title": project["title"],
            "genre": project["genre"],
            "logline": project["logline"],
            "episode_count": project["episode_count"],
            "status": project["status"],
        },
        "characters": [
            {
                "id": str(row["id"]),
                "name": row["name"],
                "role": row["role"],
                "personality": row["personality"],
                "appearance_prompt": row["appearance_prompt"],
                "ref_image_url": row["ref_image_url"],
                "voice_id": row["voice_id"],
                "subtitle_color": row.get("subtitle_color"),
            }
            for row in cast
        ],
        "episodes": [
            {
                "id": str(row["id"]),
                "episode_no": row["episode_no"],
                "title": row["title"],
                "summary": row["summary"],
                "end_hook": row["end_hook"],
                "status": row["status"],
                "has_script": bool(row["script_json"]),
            }
            for row in episode_rows
        ],
    }


@router.get(
    "/episodes/{episode_id}/shots",
    summary="查看一集已落库的分镜",
    response_model=EpisodeShotsResponse,
    responses={404: {"model": ErrorResponse}},
)
def read_episode_shots(episode_id: UUID, request: Request) -> EpisodeShotsResponse:
    engine = _engine(request)
    episode = script_service.get_episode(engine, episode_id)
    if episode is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "剧集不存在"})
    rows = storyboard_service.list_shots(engine, episode_id)
    payload = []
    for row in rows:
        shot = ShotRead(
            shot_no=row["shot_no"],
            scene=row["scene"] or "",
            shot_size=row["shot_size"] or "medium",
            camera_move=row["camera_move"] or "固定",
            visual_prompt=row["visual_prompt"] or "",
            dialogue=row["dialogue_json"] or [],
            narration=row["narration"] or "",
            importance=row["importance"],
            render_mode=row["render_mode"],
            motion_preset=row["motion_preset"] or "static",
            tags=row["tags"] or [],
            upgrade_reason=row["upgrade_reason"],
            shot_type=row.get("shot_type") or "full_image",
            background=row.get("background_key"),
            layers=row.get("layers_json") or [],
            transition_in=row.get("transition_in") or "cut",
            overlay=row.get("overlay") or "none",
            sfx=row.get("sfx_json") or [],
            props=row.get("props_json") or [],
            image_url=row["image_url"],
            video_url=row["video_url"],
            audio_url=row["audio_url"],
            duration_sec=row["duration_sec"],
            status=row["status"],
        )
        payload.append(shot)
    return EpisodeShotsResponse(
        episode_id=episode_id,
        episode_no=episode["episode_no"],
        shot_count=len(payload),
        shots=payload,
    )
