"""Script endpoints: outline and per-episode script."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.models.http import ErrorResponse
from app.models.script import (
    EpisodeIdRequest,
    EpisodeRef,
    EpisodeResponse,
    EpisodeScriptViewResponse,
    OutlineRequest,
    OutlineResponse,
    ScriptApproveRequest,
    ScriptUpdateRequest,
)
from app.providers.llm.base import LLMExhaustedError
from app.services import script_service
from app.services.media_coordination import EpisodeBusy
from app.services.script_review_ui import SCRIPT_REVIEW_HTML
from app.services.script_service import NotFound

router = APIRouter(tags=["script"])


def _engine(request: Request):
    return request.app.state.engine


def _stage_provider(request: Request, attr: str):
    state = request.app.state
    base = state.provider
    initial = getattr(state, "_initial_provider", None)
    stage = getattr(state, attr, None)
    if initial is not None and base is not initial:
        initial_stages = getattr(state, "_initial_stage_providers", {})
        if stage is None or stage is initial_stages.get(attr):
            return base
    return stage or base


def _outline_provider(request: Request):
    return _stage_provider(request, "outline_provider")


def _episode_provider(request: Request):
    return _stage_provider(request, "episode_provider")


@router.post(
    "/script/outline",
    response_model=OutlineResponse,
    summary="生成剧集大纲（剧名、梗概、角色、分集）",
    responses={400: {"model": ErrorResponse}, 502: {"model": ErrorResponse}},
)
def create_outline(payload: OutlineRequest, request: Request) -> OutlineResponse:
    try:
        outcome = script_service.create_outline(
            _engine(request), _outline_provider(request), payload
        )
    except LLMExhaustedError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "LLM_EXHAUSTED",
                "message": f"大纲生成失败（重试 {exc.attempts} 次）：{exc.last_error}",
            },
        ) from exc

    episodes = [
        EpisodeRef(
            episode_id=outcome.episode_ids[plan.episode_no],
            episode_no=plan.episode_no,
            title=plan.title,
            summary=plan.summary,
            end_hook=plan.end_hook,
        )
        for plan in outcome.outline.episodes
    ]
    return OutlineResponse(
        project_id=outcome.project_id,
        drama_title=outcome.outline.drama_title,
        logline=outcome.outline.logline,
        characters=outcome.outline.characters,
        episodes=episodes,
        usage=outcome.usage,
        attempts=outcome.attempts,
        warnings=outcome.warnings,
    )


@router.post(
    "/script/episode",
    response_model=EpisodeResponse,
    summary="把某一集大纲扩写成含对白与动作的剧本",
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        502: {"model": ErrorResponse},
    },
)
def create_episode(payload: EpisodeIdRequest, request: Request) -> EpisodeResponse:
    try:
        outcome = script_service.generate_episode_script(
            _engine(request), _episode_provider(request), payload.episode_id
        )
    except NotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)}
        ) from exc
    except LLMExhaustedError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "LLM_EXHAUSTED",
                "message": f"剧本生成失败（重试 {exc.attempts} 次）：{exc.last_error}",
            },
        ) from exc

    return EpisodeResponse(
        episode_id=outcome.episode_id,
        episode_no=outcome.episode_no,
        scenes=outcome.script.scenes,
        usage=outcome.usage,
        attempts=outcome.attempts,
        warnings=outcome.warnings,
    )


@router.get(
    "/episodes/{episode_id}/script",
    response_model=EpisodeScriptViewResponse,
    summary="查看本集剧本（含台词、动作标注与人工审查状态）",
    responses={404: {"model": ErrorResponse}},
)
def read_episode_script(episode_id: UUID, request: Request) -> EpisodeScriptViewResponse:
    try:
        return script_service.get_episode_script_view(_engine(request), episode_id)
    except NotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)}
        ) from exc


@router.put(
    "/episodes/{episode_id}/script",
    response_model=EpisodeScriptViewResponse,
    summary="人工改写本集剧本（修改台词与动作标注，并默认标记审查通过）",
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
def rewrite_episode_script(
    episode_id: UUID, payload: ScriptUpdateRequest, request: Request
) -> EpisodeScriptViewResponse:
    try:
        return script_service.update_episode_script(
            _engine(request),
            episode_id,
            payload.scenes,
            review_notes=payload.review_notes,
            approve=payload.approve,
        )
    except NotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)}
        ) from exc
    except EpisodeBusy as exc:
        raise HTTPException(
            status_code=409, detail={"code": "EPISODE_BUSY", "message": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "INVALID_REQUEST", "message": str(exc)}
        ) from exc


@router.post(
    "/episodes/{episode_id}/script/approve",
    response_model=EpisodeScriptViewResponse,
    summary="确认人工审查通过本集剧本，放行进入拆镜阶段",
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def approve_episode_script(
    episode_id: UUID,
    request: Request,
    payload: ScriptApproveRequest | None = None,
) -> EpisodeScriptViewResponse:
    try:
        return script_service.approve_episode_script(
            _engine(request),
            episode_id,
            review_notes=payload.review_notes if payload else None,
        )
    except NotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "INVALID_REQUEST", "message": str(exc)}
        ) from exc


@router.get(
    "/script-review",
    response_class=HTMLResponse,
    summary="打开可视化剧本人工审查与改写台（支持编辑台词与动作标注）",
)
def script_review_page() -> HTMLResponse:
    return HTMLResponse(SCRIPT_REVIEW_HTML)
