"""M3 endpoints: character reference upload/generation and episode shot image generation."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.models.http import ErrorResponse
from app.models.image import (
    CharacterRefsRequest,
    CharacterRefUploadRequest,
    CharacterRefUploadResponse,
    EpisodeImageGenerateRequest,
    ImageTaskResponse,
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
