"""M5 endpoints for optional episode video upgrades."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.models.http import ErrorResponse
from app.models.video import VideoGenerateRequest, VideoTaskResponse
from app.services import video_tasks
from app.services.media_coordination import EpisodeBusy
from app.services.script_service import NotFound

router = APIRouter(tags=["video"])


@router.post(
    "/video/generate",
    status_code=202,
    response_model=VideoTaskResponse,
    responses={code: {"model": ErrorResponse} for code in (400, 404, 409, 422)},
)
def submit(
    payload: VideoGenerateRequest, request: Request, response: Response
) -> VideoTaskResponse:
    try:
        task = video_tasks.submit(request.app.state.engine, payload.episode_id, payload.overwrite)
    except NotFound as exc:
        raise HTTPException(404, detail={"code": "NOT_FOUND", "message": str(exc)}) from exc
    except EpisodeBusy as exc:
        raise HTTPException(409, detail={"code": "EPISODE_BUSY", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(400, detail={"code": "INVALID_REQUEST", "message": str(exc)}) from exc
    response.headers["Location"] = f"/video/tasks/{task.task_id}"
    return task


@router.get(
    "/video/tasks/{task_id}",
    response_model=VideoTaskResponse,
    responses={code: {"model": ErrorResponse} for code in (404, 422)},
)
def get(task_id: UUID, request: Request) -> VideoTaskResponse:
    try:
        return video_tasks.get(request.app.state.engine, task_id)
    except NotFound as exc:
        raise HTTPException(404, detail={"code": "NOT_FOUND", "message": str(exc)}) from exc
