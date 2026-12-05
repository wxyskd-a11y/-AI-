"""M8 async AI character sprite sheet generation (style ref + character ref + optional rembg)."""

from __future__ import annotations

import hashlib
import logging
from uuid import UUID, uuid4

from sqlalchemy import Engine, select, update

from app.models.puppet import (
    SpriteGenerateRequest,
    SpriteGenItem,
    SpriteGenResult,
    SpriteTaskResponse,
)
from app.models.tables import (
    assets,
    character_sprites,
    characters,
    projects,
    sprite_tasks,
    utcnow,
)
from app.providers.image.base import ImageError, ImageProvider, ImageRequest, RefImage, RefRole
from app.providers.image.png import ext_for_content_type, parse_image_info
from app.providers.storage.base import ObjectStorage, StorageError, parse_s3_url
from app.services.image_prompt import build_sprite_prompt
from app.services.image_service import CallLogger, SleepFn, _default_backoff, _generate_with_retry
from app.services.media_coordination import ACTIVE, worker_lock
from app.services.puppet_assets import sprite_object_key
from app.services.script_service import NotFound
from app.services.sprite_cutout import CutoutError, CutoutProvider, add_sticker_outline

logger = logging.getLogger(__name__)
WORKER_LOCK = 730006


def submit_sprite_generation(
    engine: Engine, character_id: UUID, payload: SpriteGenerateRequest
) -> SpriteTaskResponse:
    with engine.begin() as connection:
        char = (
            connection.execute(
                select(characters.c.id, characters.c.project_id)
                .where(characters.c.id == character_id)
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if char is None:
            raise NotFound(f"角色不存在：{character_id}")
        active = (
            connection.execute(
                select(sprite_tasks).where(
                    sprite_tasks.c.character_id == character_id,
                    sprite_tasks.c.status.in_(ACTIVE),
                )
            )
            .mappings()
            .one_or_none()
        )
        if active is not None:
            return SpriteTaskResponse.model_validate(active)
        now = utcnow()
        row = (
            connection.execute(
                sprite_tasks.insert()
                .values(
                    id=uuid4(),
                    project_id=char["project_id"],
                    character_id=character_id,
                    params=payload.model_dump(mode="json"),
                    status="queued",
                    created_at=now,
                    updated_at=now,
                )
                .returning(sprite_tasks)
            )
            .mappings()
            .one()
        )
        return SpriteTaskResponse.model_validate(row)


def get_sprite_task(engine: Engine, task_id: UUID) -> SpriteTaskResponse:
    with engine.connect() as connection:
        row = (
            connection.execute(select(sprite_tasks).where(sprite_tasks.c.id == task_id))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"立绘生成任务不存在：{task_id}")
    return SpriteTaskResponse.model_validate(row)


def _read_ref(
    storage: ObjectStorage,
    url: str | None,
    name: str,
    warnings: list[str],
    *,
    role: RefRole = "character",
) -> RefImage | None:
    if not url:
        return None
    try:
        _, key = parse_s3_url(url)
        data = storage.read(key)
        content_type, _, _ = parse_image_info(data)
        return RefImage(name=name, data=data, content_type=content_type, role=role)
    except (ValueError, StorageError) as exc:
        warnings.append(f"读取参考图失败（{name}）：{exc}")
        return None


def generate_character_sprites(
    engine: Engine,
    provider: ImageProvider,
    storage: ObjectStorage,
    character_id: UUID,
    call_logger: CallLogger,
    payload: SpriteGenerateRequest,
    *,
    cutout: CutoutProvider | None = None,
    sleep_fn: SleepFn = _default_backoff,
) -> SpriteGenResult:
    with engine.connect() as connection:
        char = (
            connection.execute(select(characters).where(characters.c.id == character_id))
            .mappings()
            .one_or_none()
        )
        if char is None:
            raise NotFound(f"角色不存在：{character_id}")
        project = (
            connection.execute(select(projects).where(projects.c.id == char["project_id"]))
            .mappings()
            .one()
        )
        existing_rows = (
            connection.execute(
                select(character_sprites).where(character_sprites.c.character_id == character_id)
            )
            .mappings()
            .all()
        )

    existing_map = {
        (row["view"], row["expression"], row["variant"]): dict(row) for row in existing_rows
    }
    warnings: list[str] = []
    style_ref = _read_ref(storage, project.get("style_ref_url"), "画风参考", warnings, role="style")
    char_ref = _read_ref(
        storage, char.get("ref_image_url"), char["name"], warnings, role="character"
    )

    # Order variants so "base" is generated first and can anchor mouth_open / eyes_closed diffs.
    variant_order = sorted(
        dict.fromkeys(payload.variants),
        key=lambda v: 0 if v == "base" else (1 if v == "mouth_open" else 2),
    )
    expressions = list(dict.fromkeys(payload.expressions))
    views = list(dict.fromkeys(payload.views))

    items: list[SpriteGenItem] = []
    generated = 0
    skipped = 0
    failed: list[str] = []
    total_cost = 0.0
    base_bytes_cache: dict[tuple[str, str], tuple[bytes, str]] = {}

    for view in views:
        for expr in expressions:
            for variant in variant_order:
                slot_key = (view, expr.value, variant)
                slot_name = f"{view}/{expr.value}/{variant}"
                existing = existing_map.get(slot_key)
                if existing is not None and not payload.overwrite:
                    skipped += 1
                    items.append(
                        SpriteGenItem(
                            expression=expr,
                            view=view,
                            variant=variant,
                            url=existing["url"],
                            source="existing",
                            width=existing["width"],
                            height=existing["height"],
                        )
                    )
                    continue

                refs: list[RefImage] = []
                if style_ref is not None:
                    refs.append(style_ref)
                if char_ref is not None:
                    refs.append(char_ref)
                if variant != "base":
                    cached = base_bytes_cache.get((view, expr.value))
                    if cached is not None:
                        refs.append(
                            RefImage(
                                name="同表情基准立绘",
                                data=cached[0],
                                content_type=cached[1],
                                role="base_sprite",
                            )
                        )
                    elif (view, expr.value, "base") in existing_map:
                        base_ref = _read_ref(
                            storage,
                            existing_map[(view, expr.value, "base")]["url"],
                            "同表情基准立绘",
                            warnings,
                            role="base_sprite",
                        )
                        if base_ref is not None:
                            refs.append(base_ref)

                prompt = build_sprite_prompt(
                    dict(project),
                    dict(char),
                    expression=expr.value,
                    view=view,
                    variant=variant,
                    has_char_ref=char_ref is not None,
                    has_style_ref=style_ref is not None,
                )
                req = ImageRequest(
                    prompt=prompt,
                    aspect_ratio="1:1",
                    purpose="character_sprite",
                    ref_images=refs,
                )
                try:
                    rendered = _generate_with_retry(
                        provider, req, call_logger, episode_id=None, sleep_fn=sleep_fn
                    )
                    raw = rendered.data
                    total_cost += rendered.cost_usd
                    if payload.auto_cutout:
                        if cutout is None:
                            raise CutoutError("REMBG_UNAVAILABLE", "当前服务未启用自动抠图")
                        raw = cutout.remove_background(raw)
                    if payload.auto_cutout or payload.outline_px > 0:
                        raw = add_sticker_outline(raw, outline_px=payload.outline_px, trim=True)
                    content_type, width, height = parse_image_info(raw)
                    ext = ext_for_content_type(content_type)
                    obj_key = sprite_object_key(
                        project["id"], character_id, expr, view, variant, ext
                    )
                    stored_url = storage.put(obj_key, raw, content_type)
                    stamp = utcnow()
                    with engine.begin() as connection:
                        if existing is None:
                            connection.execute(
                                character_sprites.insert().values(
                                    id=uuid4(),
                                    project_id=project["id"],
                                    character_id=character_id,
                                    expression=expr.value,
                                    view=view,
                                    variant=variant,
                                    url=stored_url,
                                    width=width,
                                    height=height,
                                    created_at=stamp,
                                    updated_at=stamp,
                                )
                            )
                        else:
                            connection.execute(
                                update(character_sprites)
                                .where(character_sprites.c.id == existing["id"])
                                .values(
                                    url=stored_url, width=width, height=height, updated_at=stamp
                                )
                            )
                        connection.execute(
                            assets.insert().values(
                                id=uuid4(),
                                project_id=project["id"],
                                kind="character_sprite",
                                url=stored_url,
                                meta_json={
                                    "character_id": str(character_id),
                                    "character_name": char["name"],
                                    "expression": expr.value,
                                    "view": view,
                                    "variant": variant,
                                    "source": "generated",
                                    "auto_cutout": payload.auto_cutout,
                                    "outline_px": payload.outline_px,
                                    "width": width,
                                    "height": height,
                                    "sha256": hashlib.sha256(raw).hexdigest(),
                                },
                                created_at=stamp,
                                updated_at=stamp,
                            )
                        )
                    if variant == "base":
                        base_bytes_cache[(view, expr.value)] = (raw, content_type)
                    generated += 1
                    items.append(
                        SpriteGenItem(
                            expression=expr,
                            view=view,
                            variant=variant,
                            url=stored_url,
                            source="generated",
                            width=width,
                            height=height,
                        )
                    )
                except (ImageError, CutoutError, StorageError, ValueError) as exc:
                    failed.append(slot_name)
                    warnings.append(f"立绘 {slot_name} 生成失败：{exc}")
                    items.append(
                        SpriteGenItem(
                            expression=expr,
                            view=view,
                            variant=variant,
                            url=existing["url"] if existing else None,
                            source="failed",
                        )
                    )

    return SpriteGenResult(
        project_id=project["id"],
        character_id=character_id,
        character_name=char["name"],
        generated=generated,
        skipped=skipped,
        failed=failed,
        cost_usd=round(total_cost, 6),
        items=items,
        warnings=warnings,
    )


class SpriteWorker:
    def __init__(
        self,
        engine: Engine,
        provider: ImageProvider,
        storage: ObjectStorage,
        call_logger: CallLogger,
        cutout: CutoutProvider | None = None,
    ) -> None:
        self.engine = engine
        self.provider = provider
        self.storage = storage
        self.call_logger = call_logger
        self.cutout = cutout

    def run_once(self) -> bool:
        with worker_lock(self.engine, WORKER_LOCK) as acquired:
            if not acquired:
                return False
            with self.engine.begin() as connection:
                connection.execute(
                    update(sprite_tasks)
                    .where(sprite_tasks.c.status == "running")
                    .values(status="failed", error_code="SPRITE_INTERRUPTED", updated_at=utcnow())
                )
                task = (
                    connection.execute(
                        select(sprite_tasks)
                        .where(sprite_tasks.c.status == "queued")
                        .order_by(sprite_tasks.c.created_at, sprite_tasks.c.id)
                        .limit(1)
                    )
                    .mappings()
                    .one_or_none()
                )
                if task is None:
                    return False
                connection.execute(
                    update(sprite_tasks)
                    .where(sprite_tasks.c.id == task["id"])
                    .values(status="running", updated_at=utcnow())
                )

            task_id = task["id"]
            try:
                req = SpriteGenerateRequest.model_validate(task["params"] or {})
                result = generate_character_sprites(
                    self.engine,
                    self.provider,
                    self.storage,
                    task["character_id"],
                    self.call_logger,
                    req,
                    cutout=self.cutout,
                )
                if result.failed and (result.generated or result.skipped):
                    final_status = "partial_failed"
                elif result.failed:
                    final_status = "failed"
                else:
                    final_status = "completed"
                error_code = "SPRITE_PARTIAL_FAILED" if result.failed else None
                with self.engine.begin() as connection:
                    connection.execute(
                        update(sprite_tasks)
                        .where(sprite_tasks.c.id == task_id)
                        .values(
                            status=final_status,
                            result=result.model_dump(mode="json"),
                            error_code=error_code,
                            updated_at=utcnow(),
                        )
                    )
            except Exception as exc:
                code = exc.code if isinstance(exc, CutoutError) else "SPRITE_FAILED"
                logger.exception("Sprite generation task %s failed", task_id)
                with self.engine.begin() as connection:
                    connection.execute(
                        update(sprite_tasks)
                        .where(sprite_tasks.c.id == task_id)
                        .values(status="failed", error_code=code, updated_at=utcnow())
                    )
            return True
