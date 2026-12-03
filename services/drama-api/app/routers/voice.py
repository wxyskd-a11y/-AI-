"""M2 endpoints: voice assignment and per-episode dubbing."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.models.http import ErrorResponse
from app.models.script import EpisodeIdRequest
from app.models.voice import (
    VoiceAssignRequest,
    VoiceAssignResponse,
    VoiceTaskResponse,
)
from app.services import voice_service, voice_tasks
from app.services.media_coordination import EpisodeBusy
from app.services.script_service import NotFound

router = APIRouter(tags=["voice"])

_ERRORS = {400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}}


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFound):
        return HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)})
    return HTTPException(status_code=400, detail={"code": "INVALID_REQUEST", "message": str(exc)})


@router.post(
    "/voice/assign",
    response_model=VoiceAssignResponse,
    summary="为项目角色分配音色",
    responses=_ERRORS,
)
def assign_voices(payload: VoiceAssignRequest, request: Request) -> VoiceAssignResponse:
    try:
        outcome = voice_service.assign_voices(
            request.app.state.engine, request.app.state.tts, payload.project_id, payload.voices
        )
    except (NotFound, ValueError) as exc:
        raise _http_error(exc) from exc
    return VoiceAssignResponse(
        project_id=outcome.project_id,
        narrator_voice=outcome.narrator_voice,
        assignments=outcome.assignments,
        warnings=outcome.warnings,
    )


@router.post(
    "/voice/synthesize",
    response_model=VoiceTaskResponse,
    status_code=202,
    summary="为一集的每个镜头生成配音并上传对象存储",
    responses={**_ERRORS, 409: {"model": ErrorResponse}},
)
def synthesize(
    payload: EpisodeIdRequest, request: Request, response: Response
) -> VoiceTaskResponse:
    try:
        task = voice_tasks.submit(request.app.state.engine, payload.episode_id)
    except EpisodeBusy as exc:
        raise HTTPException(409, detail={"code": "EPISODE_BUSY", "message": str(exc)}) from exc
    except (NotFound, ValueError) as exc:
        raise _http_error(exc) from exc
    response.headers["Location"] = f"/voice/tasks/{task.task_id}"
    return task


@router.get(
    "/voice/tasks/{task_id}",
    response_model=VoiceTaskResponse,
    summary="查询配音任务状态与结果",
    responses={404: {"model": ErrorResponse}},
)
def get_task(task_id: UUID, request: Request) -> VoiceTaskResponse:
    try:
        return voice_tasks.get(request.app.state.engine, task_id)
    except NotFound as exc:
        raise _http_error(exc) from exc
