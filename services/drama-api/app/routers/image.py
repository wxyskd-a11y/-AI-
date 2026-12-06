"""M3 endpoints: character reference upload/generation and episode shot image generation."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.models.http import ErrorResponse
from app.models.image import (
    CharacterRefsRequest,
    CharacterRefUploadRequest,
    CharacterRefUploadResponse,
    EpisodeCGPromptsResponse,
    EpisodeImageGenerateRequest,
    ImageTaskResponse,
    ShotImageUploadRequest,
    ShotImageUploadResponse,
)
from app.providers.storage.base import StorageError
from app.services import image_service, image_tasks
from app.services.media_coordination import EpisodeBusy
from app.services.script_service import NotFound

router = APIRouter(tags=["image"])

_ERRORS = {
    400: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    502: {"model": ErrorResponse},
}


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFound):
        return HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)})
    if isinstance(exc, StorageError):
        return HTTPException(status_code=502, detail={"code": "STORAGE_ERROR", "message": str(exc)})
    return HTTPException(status_code=400, detail={"code": "INVALID_REQUEST", "message": str(exc)})


@router.put(
    "/characters/{character_id}/ref-image",
    response_model=CharacterRefUploadResponse,
    summary="上传角色参考图（立绘/设定图），写入对象存储并绑定角色",
    responses=_ERRORS,
)
def upload_character_ref(
    character_id: UUID, payload: CharacterRefUploadRequest, request: Request
) -> CharacterRefUploadResponse:
    try:
        outcome = image_service.upload_character_ref(
            request.app.state.engine,
            request.app.state.storage,
            character_id,
            image_base64=payload.image_base64,
            declared_content_type=payload.content_type,
        )
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc
    return CharacterRefUploadResponse(
        character_id=outcome.character_id,
        project_id=outcome.project_id,
        name=outcome.name,
        ref_image_url=outcome.ref_image_url,
        width=outcome.width,
        height=outcome.height,
        content_type=outcome.content_type,
    )


@router.post(
    "/image/character-refs",
    response_model=ImageTaskResponse,
    status_code=202,
    summary="异步为项目角色批量生成定妆参考图（默认保留已有参考图）",
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def generate_character_refs(
    payload: CharacterRefsRequest, request: Request, response: Response
) -> ImageTaskResponse:
    try:
        task = image_tasks.submit_character_refs(
            request.app.state.engine,
            payload.project_id,
            character_ids=payload.character_ids,
            overwrite=payload.overwrite,
        )
    except (NotFound, ValueError) as exc:
        raise _http_error(exc) from exc
    response.headers["Location"] = f"/image/tasks/{task.task_id}"
    return task


@router.post(
    "/image/generate",
    response_model=ImageTaskResponse,
    status_code=202,
    summary="异步为一集分镜生成静态画面并上传对象存储",
    responses={code: {"model": ErrorResponse} for code in (400, 404, 409)},
)
def generate_episode_images(
    payload: EpisodeImageGenerateRequest, request: Request, response: Response
) -> ImageTaskResponse:
    try:
        task = image_tasks.submit_episode_images(
            request.app.state.engine,
            payload.episode_id,
            shot_nos=payload.shot_nos,
            overwrite=payload.overwrite,
        )
    except EpisodeBusy as exc:
        raise HTTPException(409, detail={"code": "EPISODE_BUSY", "message": str(exc)}) from exc
    except (NotFound, ValueError) as exc:
        raise _http_error(exc) from exc
    response.headers["Location"] = f"/image/tasks/{task.task_id}"
    return task


@router.get(
    "/image/tasks/{task_id}",
    response_model=ImageTaskResponse,
    summary="查询生图任务状态与结果",
    responses={404: {"model": ErrorResponse}},
)
def get_task(task_id: UUID, request: Request) -> ImageTaskResponse:
    try:
        return image_tasks.get(request.app.state.engine, task_id)
    except NotFound as exc:
        raise _http_error(exc) from exc


@router.get(
    "/episodes/{episode_id}/cg-prompts",
    response_model=EpisodeCGPromptsResponse,
    summary="导出本集重点镜头（full_image）的 ChatGPT Plus 绘画提示词清单",
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def get_episode_cg_prompts(
    episode_id: UUID,
    request: Request,
    include_all: Annotated[
        bool, Query(description="是否包含全部镜头（默认仅 full_image 重点 CG）")
    ] = False,
) -> EpisodeCGPromptsResponse:
    try:
        return image_service.list_episode_cg_prompts(
            request.app.state.engine, episode_id, include_all=include_all
        )
    except (NotFound, ValueError) as exc:
        raise _http_error(exc) from exc


@router.put(
    "/episodes/{episode_id}/shots/{shot_no}/image",
    response_model=ShotImageUploadResponse,
    summary="手动上传单镜 CG 图（如 ChatGPT Plus 生成），绑定到分镜并跳过 AI 生图",
    responses={code: {"model": ErrorResponse} for code in (400, 404, 409, 502)},
)
def upload_shot_image(
    episode_id: UUID,
    shot_no: int,
    payload: ShotImageUploadRequest,
    request: Request,
) -> ShotImageUploadResponse:
    try:
        outcome = image_service.upload_shot_image(
            request.app.state.engine,
            request.app.state.storage,
            episode_id,
            shot_no,
            image_base64=payload.image_base64,
            declared_content_type=payload.content_type,
            source=payload.source,
        )
    except EpisodeBusy as exc:
        raise HTTPException(409, detail={"code": "EPISODE_BUSY", "message": str(exc)}) from exc
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc
    return ShotImageUploadResponse(
        episode_id=outcome.episode_id,
        shot_no=outcome.shot_no,
        image_url=outcome.image_url,
        source=outcome.source,
        width=outcome.width,
        height=outcome.height,
        content_type=outcome.content_type,
        status=outcome.status,
    )
