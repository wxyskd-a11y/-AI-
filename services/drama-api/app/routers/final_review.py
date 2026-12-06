"""Local final-review page and explicit human decision endpoint."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from app.models.final_review import CapCutHandoff, FinalReviewJob, HumanDecision
from app.models.http import ErrorResponse
from app.providers.storage.base import StorageError
from app.services import final_review
from app.services.script_service import NotFound

router = APIRouter(prefix="/final-review", tags=["final review"])
ERRORS = {code: {"model": ErrorResponse} for code in (404, 409, 422, 503)}


def checked(operation, *args):
    try:
        return operation(*args)
    except NotFound as exc:
        raise HTTPException(404, detail={"code": "REVIEW_NOT_FOUND", "message": str(exc)}) from exc
    except final_review.ReviewConflict as exc:
        raise HTTPException(409, detail={"code": "REVIEW_CONFLICT", "message": str(exc)}) from exc
    except (StorageError, ValueError) as exc:
        raise HTTPException(
            503, detail={"code": "REVIEW_MEDIA_UNAVAILABLE", "message": "审核文件暂不可用"}
        ) from exc


@router.get("", response_class=HTMLResponse, include_in_schema=False)
def page(request: Request) -> HTMLResponse:
    html = Path(__file__).with_name("final_review.html").read_text(encoding="utf-8")
    settings = getattr(request.app.state, "settings", None)
    capcut = "true" if getattr(settings, "capcut_handoff_enabled", False) else "false"
    html = html.replace("__CAPCUT_ENABLED__", capcut)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@router.get("/jobs", response_model=list[FinalReviewJob])
def list_jobs(request: Request):
    return final_review.list_jobs(request.app.state.engine)


def require_capcut_handoff(request: Request) -> None:
    if not request.app.state.settings.capcut_handoff_enabled:
        raise HTTPException(
            503, detail={"code": "CAPCUT_HANDOFF_DISABLED", "message": "本机尚未启用 CapCut 交接"}
        )


@router.get("/capcut/pending", response_model=list[CapCutHandoff], responses=ERRORS)
def capcut_pending(request: Request):
    require_capcut_handoff(request)
    return final_review.pending_capcut(request.app.state.engine)


@router.post("/capcut/{render_id}/imported", response_model=FinalReviewJob, responses=ERRORS)
def capcut_imported(render_id: UUID, request: Request):
    require_capcut_handoff(request)
    return checked(final_review.mark_capcut_imported, request.app.state.engine, render_id)


@router.get("/capcut/{render_id}/assets/{index}", responses=ERRORS, response_class=Response)
def capcut_asset(render_id: UUID, index: int, request: Request):
    require_capcut_handoff(request)
    media, data = checked(
        final_review.edit_asset,
        request.app.state.engine,
        request.app.state.storage,
        render_id,
        index,
    )
    return Response(data, media_type="video/mp4" if media.kind == "shot" else "audio/wav")


@router.post(
    "/capcut/{render_id}/export",
    status_code=202,
    response_model=FinalReviewJob,
    responses={**ERRORS, 413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"video/mp4": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def capcut_export(render_id: UUID, request: Request):
    require_capcut_handoff(request)
    if not request.app.state.settings.final_review_enabled:
        raise HTTPException(503, detail={"code": "REVIEW_DISABLED", "message": "请启用 AI 终审"})
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "video/mp4":
        raise HTTPException(415, detail={"code": "MP4_REQUIRED", "message": "请选择 MP4 视频"})
    with TemporaryDirectory(prefix="capcut-export-") as directory:
        path = Path(directory) / "export.mp4"
        size = 0
        with path.open("wb") as file:
            async for chunk in request.stream():
                size += len(chunk)
                if size > final_review.MAX_EDIT_EXPORT_BYTES:
                    raise HTTPException(
                        413,
                        detail={"code": "EDIT_EXPORT_TOO_LARGE", "message": "MP4 不得超过 256 MiB"},
                    )
                file.write(chunk)
        return await run_in_threadpool(
            checked,
            final_review.submit_edited,
            request.app.state.engine,
            request.app.state.storage,
            render_id,
            path,
        )


@router.get("/jobs/{render_id}", response_model=FinalReviewJob, responses=ERRORS)
def get(render_id: UUID, request: Request):
    return checked(final_review.get, request.app.state.engine, render_id)


@router.post("/jobs/{render_id}", status_code=202, response_model=FinalReviewJob, responses=ERRORS)
def submit(render_id: UUID, request: Request):
    if not request.app.state.settings.final_review_enabled:
        raise HTTPException(
            503, detail={"code": "REVIEW_DISABLED", "message": "当前服务尚未启用 Gemini 成片审查"}
        )
    return checked(final_review.submit, request.app.state.engine, render_id)


@router.post("/jobs/{render_id}/decision", response_model=FinalReviewJob, responses=ERRORS)
def decide(render_id: UUID, payload: HumanDecision, request: Request):
    return checked(final_review.decide, request.app.state.engine, render_id, payload)


@router.get("/jobs/{render_id}/video", responses=ERRORS, response_class=Response)
def video(render_id: UUID, request: Request):
    data = checked(
        final_review.media,
        request.app.state.engine,
        request.app.state.storage,
        render_id,
        "video_url",
    )
    headers = {"Cache-Control": "private, max-age=300", "Accept-Ranges": "bytes"}
    byte_range = request.headers.get("range")
    if not byte_range:
        return Response(data, media_type="video/mp4", headers=headers)
    match = re.fullmatch(r"bytes=(\d{1,12})?-(\d{1,12})?", byte_range)
    if match and any(match.groups()):
        first, last = match.groups()
        size = len(data)
        start = int(first) if first is not None else max(0, size - int(last))
        stop = min(int(last) + 1, size) if first is not None and last is not None else size
        if 0 <= start < stop:
            headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
            return Response(
                data[start:stop], status_code=206, media_type="video/mp4", headers=headers
            )
    return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{len(data)}"})


@router.get("/jobs/{render_id}/subtitles", responses=ERRORS, response_class=Response)
def subtitles(render_id: UUID, request: Request):
    data = checked(
        final_review.media,
        request.app.state.engine,
        request.app.state.storage,
        render_id,
        "subtitle_url",
    )
    return Response(
        data,
        media_type="application/x-subrip",
        headers={"Content-Disposition": 'attachment; filename="episode.srt"'},
    )
