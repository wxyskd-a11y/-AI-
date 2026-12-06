"""HTTP endpoints for searching and importing Arknights assets from external platforms (PRTS)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request

from app.models.asset_import import (
    AssetSearchResponse,
    BackgroundImportRequest,
    BackgroundImportResponse,
    BatchProjectImportRequest,
    BatchProjectImportResponse,
    SpriteImportRequest,
    SpriteImportResponse,
    SupportedSource,
)
from app.models.http import ErrorResponse
from app.providers.asset_source.base import AssetKind, AssetSourceError
from app.providers.storage.base import StorageError
from app.services import asset_import
from app.services.script_service import NotFound

router = APIRouter(tags=["asset-import"])

_ERRORS = {
    400: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    502: {"model": ErrorResponse},
}


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFound):
        return HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)})
    if isinstance(exc, AssetSourceError):
        return HTTPException(
            status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}
        )
    if isinstance(exc, StorageError):
        return HTTPException(status_code=502, detail={"code": "STORAGE_ERROR", "message": str(exc)})
    return HTTPException(status_code=400, detail={"code": "INVALID_REQUEST", "message": str(exc)})


@router.get(
    "/assets/sources/{source}/search",
    response_model=AssetSearchResponse,
    summary="检索外部素材平台（如 PRTS Wiki）的干员立绘或剧情 AVG 背景",
    responses=_ERRORS,
)
def search_source(
    source: SupportedSource,
    request: Request,
    kind: Annotated[AssetKind, Query()] = "character",
    query: Annotated[str, Query(max_length=120)] = "",
    limit: Annotated[int, Query(ge=1, le=30)] = 10,
) -> AssetSearchResponse:
    try:
        items = asset_import.search_platform_assets(
            request.app.state.asset_sources, source, kind, query, limit=limit
        )
    except (AssetSourceError, ValueError) as exc:
        raise _http_error(exc) from exc
    return AssetSearchResponse(source=source, kind=kind, query=query, items=items)


@router.post(
    "/characters/{character_id}/import-sprite",
    response_model=SpriteImportResponse,
    summary="从 PRTS 等平台导入干员基准立绘，绑定参考图并可选自动触发 AI 表情/口眼差分扩展",
    responses=_ERRORS,
)
def import_character_sprite(
    character_id: UUID,
    payload: SpriteImportRequest,
    request: Request,
) -> SpriteImportResponse:
    try:
        return asset_import.import_character_sprite(
            request.app.state.engine,
            request.app.state.storage,
            request.app.state.asset_sources,
            character_id,
            payload,
        )
    except (NotFound, AssetSourceError, StorageError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post(
    "/projects/{project_id}/backgrounds/{key}/import",
    response_model=BackgroundImportResponse,
    summary="从 PRTS 等平台导入场景 AVG 背景图并绑定到指定背景 key",
    responses=_ERRORS,
)
def import_project_background(
    project_id: UUID,
    key: str,
    payload: BackgroundImportRequest,
    request: Request,
) -> BackgroundImportResponse:
    try:
        return asset_import.import_project_background(
            request.app.state.engine,
            request.app.state.storage,
            request.app.state.asset_sources,
            project_id,
            key,
            payload,
        )
    except (NotFound, AssetSourceError, StorageError, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post(
    "/projects/{project_id}/import-assets",
    response_model=BatchProjectImportResponse,
    summary="批量从 PRTS 导入项目角色立绘（可选自动差分扩展）与场景背景",
    responses=_ERRORS,
)
def import_project_assets(
    project_id: UUID,
    payload: BatchProjectImportRequest,
    request: Request,
) -> BatchProjectImportResponse:
    try:
        return asset_import.import_project_assets_batch(
            request.app.state.engine,
            request.app.state.storage,
            request.app.state.asset_sources,
            project_id,
            payload,
        )
    except (NotFound, AssetSourceError, StorageError, ValueError) as exc:
        raise _http_error(exc) from exc
