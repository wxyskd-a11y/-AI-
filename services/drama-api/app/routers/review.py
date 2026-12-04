"""M6 endpoints: deterministic hard-rule QC (script/images/final) and manual approval."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request

from app.models.http import ErrorResponse
from app.models.review import (
    EpisodeReviewsResponse,
    ReviewDecisionRequest,
    ReviewResponse,
    ReviewRunRequest,
    ReviewStage,
)
from app.services import review_service
from app.services.review_service import ReviewError
from app.services.script_service import NotFound

router = APIRouter(tags=["review"])

_ERRORS = {400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}}


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFound):
        return HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)})
    if isinstance(exc, ReviewError):
        return HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc)})
    return HTTPException(status_code=400, detail={"code": "INVALID_REQUEST", "message": str(exc)})


@router.post(
    "/review/run",
    response_model=ReviewResponse,
    summary="对剧集的剧本分镜、静图画面或成片执行硬规则自动审查",
    responses=_ERRORS,
)
def run_review(payload: ReviewRunRequest, request: Request) -> ReviewResponse:
    settings = request.app.state.settings
    try:
        return review_service.run_review(
            request.app.state.engine,
            request.app.state.storage,
            payload.episode_id,
            payload.stage,
            blocked_terms=payload.blocked_terms,
            require_manual_approval=payload.require_manual_approval,
            budget_limit_usd=float(settings.budget_limit_usd),
            image_provider=settings.image_provider,
            gemini_image_model=settings.gemini_image_model,
            unit_image_cost_usd=payload.unit_image_cost_usd,
        )
    except (NotFound, ReviewError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post(
    "/review/{review_id}/decision",
    response_model=ReviewResponse,
    summary="人工审批审查记录（通过/驳回，可标记需重绘镜号）",
    responses=_ERRORS,
)
def decide_review(
    review_id: UUID, payload: ReviewDecisionRequest, request: Request
) -> ReviewResponse:
    try:
        return review_service.decide_review(
            request.app.state.engine,
            review_id,
            decision=payload.decision,
            reviewer_note=payload.reviewer_note,
            flagged_shots=payload.flagged_shots,
            force=payload.force,
        )
    except (NotFound, ReviewError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.get(
    "/review/{review_id}",
    response_model=ReviewResponse,
    summary="查询单条审查记录及其人工审批状态",
    responses={404: {"model": ErrorResponse}},
)
def get_review(review_id: UUID, request: Request) -> ReviewResponse:
    try:
        return review_service.get_review(request.app.state.engine, review_id)
    except NotFound as exc:
        raise _http_error(exc) from exc


@router.get(
    "/episodes/{episode_id}/reviews",
    response_model=EpisodeReviewsResponse,
    summary="查看一集的各阶段审查历史与最新门禁状态",
    responses={404: {"model": ErrorResponse}},
)
def list_episode_reviews(
    episode_id: UUID,
    request: Request,
    stage: Annotated[ReviewStage | None, Query()] = None,
) -> EpisodeReviewsResponse:
    try:
        return review_service.list_episode_reviews(
            request.app.state.engine, episode_id, stage=stage
        )
    except NotFound as exc:
        raise _http_error(exc) from exc
