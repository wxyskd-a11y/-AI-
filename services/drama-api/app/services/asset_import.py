"""Service layer for importing character sprites & backgrounds from external platforms (PRTS)."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from uuid import UUID, uuid4

from sqlalchemy import Engine, select, update

from app.models.asset_import import (
    AssetCandidateRead,
    BackgroundImportRequest,
    BackgroundImportResponse,
    BatchProjectImportRequest,
    BatchProjectImportResponse,
    SpriteImportRequest,
    SpriteImportResponse,
)
from app.models.puppet import SpriteGenerateRequest, SpriteVariant
from app.models.script import Expression
from app.models.tables import assets, characters, projects, utcnow
from app.providers.asset_source.base import AssetKind, AssetSourceError, AssetSourceProvider
from app.providers.storage.base import ObjectStorage
from app.services import image_service, puppet_assets, sprite_tasks
from app.services.script_service import NotFound

DEFAULT_EXPAND_EXPRESSIONS: tuple[Expression, ...] = (
    Expression.neutral,
    Expression.happy,
    Expression.smug,
    Expression.angry,
    Expression.surprised,
)
DEFAULT_EXPAND_VARIANTS: tuple[SpriteVariant, ...] = ("base", "mouth_open", "eyes_closed")


def _resolve_provider(
    registry: Mapping[str, AssetSourceProvider], source: str
) -> AssetSourceProvider:
    provider = registry.get(source)
    if provider is None:
        raise AssetSourceError(
            f"不支持的素材平台：{source}",
            code="UNSUPPORTED_ASSET_SOURCE",
            status_code=400,
        )
    return provider


def search_platform_assets(
    registry: Mapping[str, AssetSourceProvider],
    source: str,
    kind: AssetKind,
    query: str,
    *,
    limit: int = 10,
) -> list[AssetCandidateRead]:
    provider = _resolve_provider(registry, source)
    candidates = provider.search(kind, query, limit=limit)
    return [
        AssetCandidateRead(
            source=item.source,
            kind=item.kind,
            title=item.title,
            url=item.url,
            page_url=item.page_url,
            width=item.width,
            height=item.height,
        )
        for item in candidates
    ]


def _record_provenance(
    engine: Engine,
    *,
    project_id: UUID,
    kind: str,
    stored_url: str,
    meta: dict,
) -> None:
    stamp = utcnow()
    with engine.begin() as connection:
        connection.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind=kind,
                url=stored_url,
                meta_json=meta,
                created_at=stamp,
                updated_at=stamp,
            )
        )


def import_character_sprite(
    engine: Engine,
    storage: ObjectStorage,
    registry: Mapping[str, AssetSourceProvider],
    character_id: UUID,
    payload: SpriteImportRequest,
) -> SpriteImportResponse:
    with engine.connect() as connection:
        char = (
            connection.execute(select(characters).where(characters.c.id == character_id))
            .mappings()
            .one_or_none()
        )
    if char is None:
        raise NotFound(f"角色不存在：{character_id}")

    provider = _resolve_provider(registry, payload.source)
    operator_name = payload.operator_name or (None if payload.source_url else char["name"])
    imported = provider.fetch_character_sprite(
        operator_name,
        url=payload.source_url,
        stage=payload.stage,
    )

    encoded = base64.b64encode(imported.data).decode("ascii")

    # 1. Bind as character reference image (used by M3 key-shot Gemini & M8 sprite expansion).
    ref_outcome = image_service.upload_character_ref(
        engine,
        storage,
        character_id,
        image_base64=encoded,
        declared_content_type=imported.content_type,
    )

    # 2. Save as base puppet sprite (PRTS operator PNGs are transparent; trim optional).
    sprite_item = puppet_assets.upload_character_sprite(
        engine,
        storage,
        character_id,
        payload.expression,
        image_base64=encoded,
        declared_content_type=imported.content_type,
        view=payload.view,
        variant=payload.variant,
        auto_cutout=False,
        outline_px=payload.outline_px,
        trim_transparent=payload.trim_transparent,
    )

    if payload.subtitle_color:
        puppet_assets.set_character_subtitle_color(engine, character_id, payload.subtitle_color)

    # 3. Record external platform provenance on assets table.
    _record_provenance(
        engine,
        project_id=char["project_id"],
        kind="platform_sprite_import",
        stored_url=sprite_item.url,
        meta={
            "character_id": str(character_id),
            "character_name": char["name"],
            "operator_name": operator_name,
            "stage": payload.stage,
            "source": imported.source,
            "source_url": imported.source_url,
            "source_title": imported.title,
            "page_url": imported.page_url,
            "ref_image_url": ref_outcome.ref_image_url,
            "sha256": hashlib.sha256(imported.data).hexdigest(),
        },
    )

    # 4. Optionally queue AI multi-expression / mouth-open / eyes-closed expansion.
    expansion_task = None
    if payload.auto_expand_sprites:
        gen_req = SpriteGenerateRequest(
            expressions=list(payload.expand_expressions or DEFAULT_EXPAND_EXPRESSIONS),
            views=[payload.view],
            variants=list(payload.expand_variants or DEFAULT_EXPAND_VARIANTS),
            overwrite=False,
            auto_cutout=False,
            outline_px=payload.outline_px,
        )
        expansion_task = sprite_tasks.submit_sprite_generation(engine, character_id, gen_req)

    return SpriteImportResponse(
        sprite=sprite_item,
        ref_image_url=ref_outcome.ref_image_url,
        source=imported.source,
        source_url=imported.source_url,
        source_title=imported.title,
        expansion_task=expansion_task,
    )


def import_project_background(
    engine: Engine,
    storage: ObjectStorage,
    registry: Mapping[str, AssetSourceProvider],
    project_id: UUID,
    key: str,
    payload: BackgroundImportRequest,
) -> BackgroundImportResponse:
    with engine.connect() as connection:
        exists = connection.execute(
            select(projects.c.id).where(projects.c.id == project_id)
        ).scalar_one_or_none()
    if exists is None:
        raise NotFound(f"项目不存在：{project_id}")

    provider = _resolve_provider(registry, payload.source)
    imported = provider.fetch_background(payload.query, url=payload.source_url)
    encoded = base64.b64encode(imported.data).decode("ascii")

    bg_item = puppet_assets.upload_scene_background(
        engine,
        storage,
        project_id,
        key,
        image_base64=encoded,
        declared_content_type=imported.content_type,
    )

    _record_provenance(
        engine,
        project_id=project_id,
        kind="platform_background_import",
        stored_url=bg_item.url,
        meta={
            "background_key": bg_item.key,
            "query": payload.query,
            "source": imported.source,
            "source_url": imported.source_url,
            "source_title": imported.title,
            "page_url": imported.page_url,
            "sha256": hashlib.sha256(imported.data).hexdigest(),
        },
    )

    return BackgroundImportResponse(
        background=bg_item,
        source=imported.source,
        source_url=imported.source_url,
        source_title=imported.title,
    )


def import_project_assets_batch(
    engine: Engine,
    storage: ObjectStorage,
    registry: Mapping[str, AssetSourceProvider],
    project_id: UUID,
    payload: BatchProjectImportRequest,
) -> BatchProjectImportResponse:
    with engine.connect() as connection:
        project_exists = connection.execute(
            select(projects.c.id).where(projects.c.id == project_id)
        ).scalar_one_or_none()
        if project_exists is None:
            raise NotFound(f"项目不存在：{project_id}")
        cast = (
            connection.execute(select(characters).where(characters.c.project_id == project_id))
            .mappings()
            .all()
        )

    by_id = {row["id"]: row for row in cast}
    by_name = {row["name"]: row for row in cast}

    char_results: list[SpriteImportResponse] = []
    expansion_ids: list[UUID] = []
    for item in payload.characters:
        target = by_id.get(item.character_id) if item.character_id else None
        if target is None and item.character_name:
            target = by_name.get(item.character_name)
        if target is None:
            label = str(item.character_id or item.character_name)
            raise NotFound(f"项目中找不到角色：{label}")

        auto_expand = (
            payload.auto_expand_sprites
            if item.auto_expand_sprites is None
            else item.auto_expand_sprites
        )
        req = SpriteImportRequest(
            source=payload.source,
            operator_name=item.operator_name or target["name"],
            source_url=item.source_url,
            stage=item.stage,
            outline_px=item.outline_px,
            trim_transparent=item.trim_transparent,
            subtitle_color=item.subtitle_color,
            auto_expand_sprites=auto_expand,
            expand_expressions=payload.expand_expressions,
            expand_variants=payload.expand_variants,
        )
        res = import_character_sprite(engine, storage, registry, target["id"], req)
        char_results.append(res)
        if res.expansion_task is not None:
            expansion_ids.append(res.expansion_task.task_id)

    bg_results: list[BackgroundImportResponse] = []
    for bg in payload.backgrounds:
        bg_req = BackgroundImportRequest(
            source=payload.source,
            query=bg.query,
            source_url=bg.source_url,
        )
        bg_results.append(
            import_project_background(engine, storage, registry, project_id, bg.key, bg_req)
        )

    # Ensure project defaults to puppet hybrid mode once sprites/backgrounds are imported.
    if char_results or bg_results:
        with engine.begin() as connection:
            connection.execute(
                update(projects)
                .where(projects.c.id == project_id)
                .values(render_style="puppet", updated_at=utcnow())
            )

    return BatchProjectImportResponse(
        project_id=project_id,
        characters=char_results,
        backgrounds=bg_results,
        expansion_task_ids=expansion_ids,
    )
