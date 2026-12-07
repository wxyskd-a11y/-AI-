"""M7 endpoints: character sprites, scene backgrounds, subtitle colors, and puppet shot layout."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.models.http import ErrorResponse
from app.models.puppet import (
    BackgroundItem,
    BackgroundListResponse,
    BackgroundUploadRequest,
    BgmUploadRequest,
    BgmUploadResponse,
    CharacterStyleRequest,
    CharacterStyleResponse,
    FxItem,
    LibraryAssetsResponse,
    ProjectSettingsPatchRequest,
    ProjectSettingsResponse,
    PropItem,
    PropListResponse,
    PropUploadRequest,
    SfxUploadRequest,
    SfxUploadResponse,
    ShotPuppetPatchRequest,
    SpriteGenerateRequest,
    SpriteItem,
    SpriteListResponse,
    SpriteTaskResponse,
    SpriteUploadRequest,
    SpriteView,
    StyleRefUploadRequest,
    StyleRefUploadResponse,
)
from app.models.rig import RigRead, RigUpload
from app.models.script import Expression, ShotRead
from app.providers.storage.base import StorageError
from app.services import fx_library, puppet_assets, sprite_tasks
from app.services.media_coordination import EpisodeBusy
from app.services.script_service import NotFound
from app.services.sprite_cutout import CutoutError

router = APIRouter(tags=["puppet"])

_ERRORS = {
    400: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    502: {"model": ErrorResponse},
}


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFound):
        return HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)})
    if isinstance(exc, EpisodeBusy):
        return HTTPException(status_code=409, detail={"code": "EPISODE_BUSY", "message": str(exc)})
    if isinstance(exc, StorageError):
        return HTTPException(status_code=502, detail={"code": "STORAGE_ERROR", "message": str(exc)})
    if isinstance(exc, CutoutError):
        return HTTPException(status_code=502, detail={"code": exc.code, "message": str(exc)})
    return HTTPException(status_code=400, detail={"code": "INVALID_REQUEST", "message": str(exc)})


@router.put(
    "/characters/{character_id}/rigs/{view}",
    response_model=RigRead,
    summary="上传角色的分层 PNG 部件与变换中心",
    responses=_ERRORS,
)
def upload_character_rig(
    character_id: UUID, view: SpriteView, payload: RigUpload, request: Request
) -> RigRead:
    try:
        return puppet_assets.upload_character_rig(
            request.app.state.engine, request.app.state.storage, character_id, view, payload
        )
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc


@router.get(
    "/characters/{character_id}/rigs/{view}",
    response_model=RigRead,
    summary="获取角色部件、画布尺寸与变换中心",
    responses={404: {"model": ErrorResponse}},
)
def get_character_rig(character_id: UUID, view: SpriteView, request: Request) -> RigRead:
    try:
        return puppet_assets.get_character_rig(request.app.state.engine, character_id, view)
    except NotFound as exc:
        raise _http_error(exc) from exc


@router.put(
    "/characters/{character_id}/sprites/{expression}",
    response_model=SpriteItem,
    summary="上传角色透明底立绘（按表情、朝向与口眼差分）",
    responses=_ERRORS,
)
def upload_character_sprite(
    character_id: UUID,
    expression: Expression,
    payload: SpriteUploadRequest,
    request: Request,
) -> SpriteItem:
    try:
        return puppet_assets.upload_character_sprite(
            request.app.state.engine,
            request.app.state.storage,
            character_id,
            expression,
            image_base64=payload.image_base64,
            declared_content_type=payload.content_type,
            view=payload.view,
            variant=payload.variant,
            auto_cutout=payload.auto_cutout,
            outline_px=payload.outline_px,
            trim_transparent=payload.trim_transparent,
            cutout=getattr(request.app.state, "cutout", None),
        )
    except (NotFound, ValueError, StorageError, CutoutError) as exc:
        raise _http_error(exc) from exc


@router.get(
    "/characters/{character_id}/sprites",
    response_model=SpriteListResponse,
    summary="查看角色已上传的全部立绘差分",
    responses={404: {"model": ErrorResponse}},
)
def list_character_sprites(character_id: UUID, request: Request) -> SpriteListResponse:
    try:
        items = puppet_assets.list_character_sprites(request.app.state.engine, character_id)
    except NotFound as exc:
        raise _http_error(exc) from exc
    return SpriteListResponse(character_id=character_id, sprites=items)


@router.patch(
    "/characters/{character_id}/style",
    response_model=CharacterStyleResponse,
    summary="设置角色的专属字幕颜色（#RRGGBB）",
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def update_character_style(
    character_id: UUID, payload: CharacterStyleRequest, request: Request
) -> CharacterStyleResponse:
    try:
        return puppet_assets.set_character_subtitle_color(
            request.app.state.engine, character_id, payload.subtitle_color
        )
    except (NotFound, ValueError) as exc:
        raise _http_error(exc) from exc


@router.put(
    "/projects/{project_id}/backgrounds/{key}",
    response_model=BackgroundItem,
    summary="上传场景无人物空镜背景图（供多个分镜复用）",
    responses=_ERRORS,
)
def upload_scene_background(
    project_id: UUID,
    key: str,
    payload: BackgroundUploadRequest,
    request: Request,
) -> BackgroundItem:
    try:
        return puppet_assets.upload_scene_background(
            request.app.state.engine,
            request.app.state.storage,
            project_id,
            key,
            image_base64=payload.image_base64,
            declared_content_type=payload.content_type,
        )
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc


@router.get(
    "/projects/{project_id}/backgrounds",
    response_model=BackgroundListResponse,
    summary="查看项目已上传的全部场景背景",
    responses={404: {"model": ErrorResponse}},
)
def list_scene_backgrounds(project_id: UUID, request: Request) -> BackgroundListResponse:
    try:
        items = puppet_assets.list_scene_backgrounds(request.app.state.engine, project_id)
    except NotFound as exc:
        raise _http_error(exc) from exc
    return BackgroundListResponse(project_id=project_id, backgrounds=items)


@router.patch(
    "/episodes/{episode_id}/shots/{shot_no}/puppet",
    response_model=ShotRead,
    summary="调整单个镜头的分层立绘排布（背景、站位、入场、转场与叠加层）",
    responses={code: {"model": ErrorResponse} for code in (400, 404, 409)},
)
def patch_shot_puppet(
    episode_id: UUID,
    shot_no: int,
    payload: ShotPuppetPatchRequest,
    request: Request,
) -> ShotRead:
    try:
        row = puppet_assets.update_shot_puppet_layout(
            request.app.state.engine, episode_id, shot_no, payload
        )
    except (NotFound, EpisodeBusy, ValueError) as exc:
        raise _http_error(exc) from exc
    return ShotRead(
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


@router.put(
    "/projects/{project_id}/style-ref",
    response_model=StyleRefUploadResponse,
    summary="上传项目级画风参考图（供 AI 批量生成同画风官方比例立绘差分）",
    responses=_ERRORS,
)
def upload_style_ref(
    project_id: UUID, payload: StyleRefUploadRequest, request: Request
) -> StyleRefUploadResponse:
    try:
        return puppet_assets.upload_project_style_ref(
            request.app.state.engine,
            request.app.state.storage,
            project_id,
            image_base64=payload.image_base64,
            declared_content_type=payload.content_type,
        )
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc


@router.put(
    "/projects/{project_id}/bgm",
    response_model=BgmUploadResponse,
    summary="上传项目背景音乐 BGM（支持 WAV/MP3/OGG/M4A，渲染时自动人声闪避压低）",
    responses=_ERRORS,
)
def upload_bgm(project_id: UUID, payload: BgmUploadRequest, request: Request) -> BgmUploadResponse:
    try:
        return puppet_assets.upload_project_bgm(
            request.app.state.engine,
            request.app.state.storage,
            project_id,
            audio_base64=payload.audio_base64,
            declared_content_type=payload.content_type,
            volume=payload.volume,
        )
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc


@router.put(
    "/projects/{project_id}/sfx/{key}",
    response_model=SfxUploadResponse,
    summary="上传项目自定义音效（覆盖或扩充内置 pop/boing/shock/sparkle/whoosh/bonk）",
    responses=_ERRORS,
)
def upload_sfx(
    project_id: UUID, key: str, payload: SfxUploadRequest, request: Request
) -> SfxUploadResponse:
    try:
        return puppet_assets.upload_project_sfx(
            request.app.state.engine,
            request.app.state.storage,
            project_id,
            key,
            audio_base64=payload.audio_base64,
            declared_content_type=payload.content_type,
        )
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc


@router.patch(
    "/projects/{project_id}/settings",
    response_model=ProjectSettingsResponse,
    summary="调整项目的渲染风格、输出清晰度（720p/1080p）、剧本模式（serial/skit）与 BGM 音量",
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def patch_project_settings(
    project_id: UUID, payload: ProjectSettingsPatchRequest, request: Request
) -> ProjectSettingsResponse:
    try:
        return puppet_assets.patch_project_settings(request.app.state.engine, project_id, payload)
    except (NotFound, ValueError) as exc:
        raise _http_error(exc) from exc


@router.post(
    "/characters/{character_id}/sprites/generate",
    response_model=SpriteTaskResponse,
    status_code=202,
    summary="异步调用生图适配器（画风+官方立绘参考）批量生成多表情角色立绘，可选自动抠图",
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def generate_sprites(
    character_id: UUID,
    payload: SpriteGenerateRequest,
    request: Request,
    response: Response,
) -> SpriteTaskResponse:
    try:
        task = sprite_tasks.submit_sprite_generation(
            request.app.state.engine, character_id, payload
        )
    except (NotFound, ValueError) as exc:
        raise _http_error(exc) from exc
    response.headers["Location"] = f"/puppet/sprite-tasks/{task.task_id}"
    return task


@router.get(
    "/puppet/sprite-tasks/{task_id}",
    response_model=SpriteTaskResponse,
    summary="查询立绘批量生成任务状态与结果",
    responses={404: {"model": ErrorResponse}},
)
def get_sprite_task(task_id: UUID, request: Request) -> SpriteTaskResponse:
    try:
        return sprite_tasks.get_sprite_task(request.app.state.engine, task_id)
    except NotFound as exc:
        raise _http_error(exc) from exc


@router.put(
    "/projects/{project_id}/props/{key}",
    response_model=PropItem,
    summary="上传透明底道具贴图（如墨镜、红章档案、平板、卡尔顿玩偶，供镜头 props 复用）",
    responses=_ERRORS,
)
def upload_project_prop(
    project_id: UUID, key: str, payload: PropUploadRequest, request: Request
) -> PropItem:
    try:
        return puppet_assets.upload_project_prop(
            request.app.state.engine,
            request.app.state.storage,
            project_id,
            key,
            image_base64=payload.image_base64,
            declared_content_type=payload.content_type,
            auto_cutout=payload.auto_cutout,
            outline_px=payload.outline_px,
            trim_transparent=payload.trim_transparent,
            cutout=getattr(request.app.state, "cutout", None),
        )
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc


@router.get(
    "/projects/{project_id}/props",
    response_model=PropListResponse,
    summary="查看项目已上传的道具贴图清单",
    responses={404: {"model": ErrorResponse}},
)
def list_project_props(project_id: UUID, request: Request) -> PropListResponse:
    try:
        items = puppet_assets.list_project_props(request.app.state.engine, project_id)
    except NotFound as exc:
        raise _http_error(exc) from exc
    return PropListResponse(project_id=project_id, props=items)


@router.put(
    "/projects/{project_id}/fx/{key}",
    response_model=FxItem,
    summary="上传项目自定义透明特效图（可用于镜头 overlay 或角色 layers[].fx）",
    responses=_ERRORS,
)
def upload_project_fx(
    project_id: UUID, key: str, payload: PropUploadRequest, request: Request
) -> FxItem:
    try:
        return puppet_assets.upload_project_fx(
            request.app.state.engine,
            request.app.state.storage,
            project_id,
            key,
            image_base64=payload.image_base64,
            declared_content_type=payload.content_type,
            auto_cutout=payload.auto_cutout,
            outline_px=payload.outline_px,
            trim_transparent=payload.trim_transparent,
            cutout=getattr(request.app.state, "cutout", None),
        )
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc


@router.put(
    "/projects/{project_id}/stickers/{key}",
    response_model=PropItem,
    summary="统一上传透明底道具/特效贴图（既可铺全屏作特效，也可挂角色任意部位作道具）",
    responses=_ERRORS,
)
def upload_project_sticker(
    project_id: UUID, key: str, payload: PropUploadRequest, request: Request
) -> PropItem:
    try:
        return puppet_assets.upload_project_sticker(
            request.app.state.engine,
            request.app.state.storage,
            project_id,
            key,
            image_base64=payload.image_base64,
            declared_content_type=payload.content_type,
            auto_cutout=payload.auto_cutout,
            outline_px=payload.outline_px,
            trim_transparent=payload.trim_transparent,
            cutout=getattr(request.app.state, "cutout", None),
        )
    except (NotFound, ValueError, StorageError) as exc:
        raise _http_error(exc) from exc


@router.get(
    "/projects/{project_id}/stickers",
    response_model=PropListResponse,
    summary="查看项目已上传的全部统一道具/特效贴纸",
    responses={404: {"model": ErrorResponse}},
)
def list_project_stickers(project_id: UUID, request: Request) -> PropListResponse:
    try:
        items = puppet_assets.list_project_props(request.app.state.engine, project_id)
    except NotFound as exc:
        raise _http_error(exc) from exc
    return PropListResponse(project_id=project_id, props=items)


@router.get(
    "/library/assets",
    response_model=LibraryAssetsResponse,
    summary="查看本机统一贴纸素材库（stickers/ 及兼容 props/、fx/）与内置清单",
)
def list_library_assets(request: Request) -> LibraryAssetsResponse:
    settings = getattr(request.app.state, "settings", None)
    library_dir = getattr(settings, "asset_library_dir", "/data/library")
    local = fx_library.list_local_library(library_dir)
    return LibraryAssetsResponse(
        library_dir=str(library_dir),
        stickers_dir=f"{str(library_dir).rstrip('/')}/stickers",
        local_stickers=local["stickers"],
        builtin_char_fx=list(fx_library.BUILTIN_CHAR_FX),
        builtin_overlays=list(fx_library.BUILTIN_OVERLAYS),
        builtin_props=list(fx_library.BUILTIN_PROPS),
        local_props=local["props"],
        local_fx=local["fx"],
    )
