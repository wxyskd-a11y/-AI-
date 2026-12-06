"""Submit an episode render and read its persisted status."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.models.http import ErrorResponse
from app.models.render import RenderEpisodeRequest, RenderTaskResponse
from app.services import render_tasks
from app.services.media_coordination import EpisodeBusy
from app.services.script_service import NotFound

router = APIRouter(tags=["render"])


@router.post(
    "/render/episode",
    status_code=202,
    response_model=RenderTaskResponse,
    responses={code: {"model": ErrorResponse} for code in (400, 404, 409, 422)},
)
def submit(
    payload: RenderEpisodeRequest, request: Request, response: Response
) -> RenderTaskResponse:
    settings = request.app.state.settings
    mode = payload.edit_mode or ("capcut" if settings.capcut_default_edit else "direct")
    if mode == "capcut" and not (settings.capcut_handoff_enabled and settings.final_review_enabled):
        raise HTTPException(
            409, detail={"code": "CAPCUT_EDIT_DISABLED", "message": "请启用 CapCut 交接和 AI 审查"}
        )
    try:
        task = render_tasks.submit(request.app.state.engine, payload.episode_id, mode)
    except NotFound as exc:
        raise HTTPException(404, detail={"code": "NOT_FOUND", "message": str(exc)}) from exc
    except EpisodeBusy as exc:
        raise HTTPException(409, detail={"code": "EPISODE_BUSY", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(
            400, detail={"code": "RENDER_INPUT_NOT_READY", "message": str(exc)}
        ) from exc
    response.headers["Location"] = f"/render/tasks/{task.task_id}"
    return task


@router.get(
    "/render/tasks/{task_id}",
    response_model=RenderTaskResponse,
    responses={code: {"model": ErrorResponse} for code in (404, 422)},
)
def get(task_id: UUID, request: Request) -> RenderTaskResponse:
    try:
        return render_tasks.get(request.app.state.engine, task_id)
    except NotFound as exc:
        raise HTTPException(404, detail={"code": "NOT_FOUND", "message": str(exc)}) from exc
