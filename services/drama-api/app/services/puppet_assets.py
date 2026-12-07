"""Storage and CRUD for M7 puppet assets: character sprites, scene backgrounds and styling."""

from __future__ import annotations

import base64
import binascii
import hashlib
from io import BytesIO
from uuid import UUID, uuid4

from PIL import Image
from sqlalchemy import Engine, select, update

from app.models.puppet import (
    AllowedAudioMime,
    BackgroundItem,
    BgmUploadResponse,
    CharacterStyleResponse,
    FxItem,
    ProjectSettingsPatchRequest,
    ProjectSettingsResponse,
    PropItem,
    SfxUploadResponse,
    ShotPuppetPatchRequest,
    SpriteItem,
    SpriteVariant,
    SpriteView,
    StyleRefUploadResponse,
)
from app.models.rig import MAX_RIG_BYTES, RigPartAsset, RigRead, RigUpload
from app.models.script import _OVERLAY_ALIASES, BUILTIN_OVERLAY_KINDS, Expression
from app.models.tables import (
    assets,
    character_rigs,
    character_sprites,
    characters,
    episodes,
    projects,
    scene_backgrounds,
    shots,
    utcnow,
)
from app.providers.image.png import ext_for_content_type, parse_image_info
from app.providers.storage.base import ObjectStorage
from app.rules import _normalize_puppet_layers
from app.services.image_service import MAX_UPLOAD_BYTES
from app.services.media_coordination import require_no_render
from app.services.script_service import NotFound
from app.services.sprite_cutout import CutoutError, CutoutProvider, add_sticker_outline


def _decode_upload(
    image_base64: str, declared_content_type: str | None
) -> tuple[bytes, str, int, int, str]:
    raw_b64 = image_base64.strip()
    if raw_b64.startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1].strip()
    try:
        data = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("image_base64 不是合法的 Base64 编码") from None
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"图片体积超过上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    content_type, width, height = parse_image_info(data)
    if declared_content_type and declared_content_type != content_type:
        raise ValueError(
            f"声明的 content_type（{declared_content_type}）与实际图片格式（{content_type}）不一致"
        )
    return data, content_type, width, height, ext_for_content_type(content_type)


def upload_character_rig(
    engine: Engine,
    storage: ObjectStorage,
    character_id: UUID,
    view: SpriteView,
    payload: RigUpload,
) -> RigRead:
    with engine.connect() as connection:
        project_id = connection.execute(
            select(characters.c.project_id).where(characters.c.id == character_id)
        ).scalar_one_or_none()
    if project_id is None:
        raise NotFound(f"角色不存在：{character_id}")

    decoded: list[list[bytes]] = []
    size: tuple[int, int] | None = None
    for part in payload.parts:
        images = [part.image_base64]
        if part.mouth_open_image_base64 is not None:
            images.append(part.mouth_open_image_base64)
        buffers = []
        for encoded in images:
            data, _, width, height, _ = _decode_upload(encoded, "image/png")
            if (size is not None and size != (width, height)) or max(width, height) > 2048:
                raise ValueError("所有部件和嘴型 PNG 必须共用同一画布，最长边不能超过 2048 像素")
            if max(width / height, height / width) > 4:
                raise ValueError("部件画布的最长边不能超过最短边的四倍")
            try:
                with Image.open(BytesIO(data)) as image:
                    alpha = image.convert("RGBA").getchannel("A")
                    if alpha.getextrema()[0] == 255 or not alpha.getbbox():
                        raise ValueError("部件 PNG 需要包含可见内容与透明区域")
            except (OSError, Image.DecompressionBombError):
                raise ValueError("部件 PNG 无法解码") from None
            size = (width, height)
            buffers.append(data)
        decoded.append(buffers)
    if sum(len(data) for buffers in decoded for data in buffers) > MAX_RIG_BYTES:
        raise ValueError("部件和嘴型 PNG 总大小不能超过 12 MiB")
    assert size is not None

    parts = []
    prefix = f"projects/{project_id}/characters/{character_id}/rigs/{view}"
    for part, buffers in zip(payload.parts, decoded, strict=True):
        urls = [
            storage.put(f"{prefix}/{hashlib.sha256(data).hexdigest()}.png", data, "image/png")
            for data in buffers
        ]
        parts.append(
            RigPartAsset(
                **part.model_dump(exclude={"image_base64", "mouth_open_image_base64"}),
                url=urls[0],
                mouth_open_url=urls[1] if len(urls) > 1 else None,
            )
        )
    result = RigRead(
        character_id=character_id, view=view, width=size[0], height=size[1], parts=parts
    )
    values = result.model_dump()
    slot = (character_rigs.c.character_id == character_id, character_rigs.c.view == view)
    with engine.begin() as connection:
        owner = connection.execute(
            select(characters.c.name).where(characters.c.id == character_id).with_for_update()
        ).scalar_one_or_none()
        if owner is None:
            raise NotFound(f"角色不存在：{character_id}")
        previous = connection.execute(
            select(character_rigs.c.parts).where(*slot)
        ).scalar_one_or_none()
        if previous is not None:
            removed = {part["name"] for part in previous} - {part.name for part in parts}
            if removed:
                layouts = connection.execute(
                    select(shots.c.layers_json)
                    .join(episodes, episodes.c.id == shots.c.episode_id)
                    .where(episodes.c.project_id == project_id, shots.c.shot_type == "puppet")
                ).scalars()
                for layout in layouts:
                    for layer in layout or []:
                        if layer.get("character") == owner and layer.get("view", "front") == view:
                            used = removed.intersection(layer.get("part_motion") or {})
                            if used:
                                raise ValueError(f"部件仍被镜头使用：{', '.join(sorted(used))}")

            connection.execute(
                update(character_rigs).where(*slot).values(**values, updated_at=utcnow())
            )
        else:
            connection.execute(
                character_rigs.insert().values(**values, project_id=project_id, updated_at=utcnow())
            )
    return result


def get_character_rig(engine: Engine, character_id: UUID, view: SpriteView) -> RigRead:
    with engine.connect() as connection:
        row = (
            connection.execute(
                select(character_rigs).where(
                    character_rigs.c.character_id == character_id, character_rigs.c.view == view
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"角色 {character_id} 尚未上传 {view} 部件")
    return RigRead.model_validate(row)


def sprite_object_key(
    project_id: UUID,
    character_id: UUID,
    expression: Expression,
    view: SpriteView,
    variant: SpriteVariant,
    ext: str,
) -> str:
    return (
        f"projects/{project_id}/characters/{character_id}"
        f"/sprites/{view}/{expression.value}_{variant}.{ext}"
    )


def background_object_key(project_id: UUID, key: str, ext: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"projects/{project_id}/backgrounds/{digest}.{ext}"


def upload_character_sprite(
    engine: Engine,
    storage: ObjectStorage,
    character_id: UUID,
    expression: Expression,
    *,
    image_base64: str,
    declared_content_type: str | None = None,
    view: SpriteView = "front",
    variant: SpriteVariant = "base",
    auto_cutout: bool = False,
    outline_px: int = 0,
    trim_transparent: bool = False,
    cutout: CutoutProvider | None = None,
) -> SpriteItem:
    with engine.connect() as connection:
        char = (
            connection.execute(select(characters).where(characters.c.id == character_id))
            .mappings()
            .one_or_none()
        )
    if char is None:
        raise NotFound(f"角色不存在：{character_id}")

    data, content_type, width, height, ext = _decode_upload(image_base64, declared_content_type)
    if auto_cutout:
        if cutout is None:
            raise CutoutError("REMBG_UNAVAILABLE", "当前服务未启用自动抠图")
        data = cutout.remove_background(data)
    if auto_cutout or outline_px > 0 or trim_transparent:
        data = add_sticker_outline(
            data,
            outline_px=outline_px,
            trim=trim_transparent or auto_cutout or outline_px > 0,
        )
        content_type, width, height = parse_image_info(data)
        ext = ext_for_content_type(content_type)
    project_id = char["project_id"]
    obj_key = sprite_object_key(project_id, character_id, expression, view, variant, ext)
    stored_url = storage.put(obj_key, data, content_type)
    stamp = utcnow()
    meta = {
        "character_id": str(character_id),
        "character_name": char["name"],
        "expression": expression.value,
        "view": view,
        "variant": variant,
        "content_type": content_type,
        "width": width,
        "height": height,
        "sha256": hashlib.sha256(data).hexdigest(),
    }

    with engine.begin() as connection:
        existing = (
            connection.execute(
                select(character_sprites).where(
                    character_sprites.c.character_id == character_id,
                    character_sprites.c.expression == expression.value,
                    character_sprites.c.view == view,
                    character_sprites.c.variant == variant,
                )
            )
            .mappings()
            .one_or_none()
        )
        if existing is None:
            sprite_id = uuid4()
            connection.execute(
                character_sprites.insert().values(
                    id=sprite_id,
                    project_id=project_id,
                    character_id=character_id,
                    expression=expression.value,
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
            sprite_id = existing["id"]
            connection.execute(
                update(character_sprites)
                .where(character_sprites.c.id == sprite_id)
                .values(url=stored_url, width=width, height=height, updated_at=stamp)
            )
        connection.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="character_sprite",
                url=stored_url,
                meta_json=meta,
                created_at=stamp,
                updated_at=stamp,
            )
        )

    return SpriteItem(
        sprite_id=sprite_id,
        character_id=character_id,
        project_id=project_id,
        character_name=char["name"],
        expression=expression,
        view=view,
        variant=variant,
        url=stored_url,
        width=width,
        height=height,
    )


def list_character_sprites(engine: Engine, character_id: UUID) -> list[SpriteItem]:
    with engine.connect() as connection:
        char = (
            connection.execute(select(characters).where(characters.c.id == character_id))
            .mappings()
            .one_or_none()
        )
        if char is None:
            raise NotFound(f"角色不存在：{character_id}")
        rows = (
            connection.execute(
                select(character_sprites)
                .where(character_sprites.c.character_id == character_id)
                .order_by(
                    character_sprites.c.view,
                    character_sprites.c.expression,
                    character_sprites.c.variant,
                )
            )
            .mappings()
            .all()
        )
    return [
        SpriteItem(
            sprite_id=row["id"],
            character_id=row["character_id"],
            project_id=row["project_id"],
            character_name=char["name"],
            expression=Expression(row["expression"]),
            view=row["view"],
            variant=row["variant"],
            url=row["url"],
            width=row["width"],
            height=row["height"],
        )
        for row in rows
    ]


def upload_scene_background(
    engine: Engine,
    storage: ObjectStorage,
    project_id: UUID,
    key: str,
    *,
    image_base64: str,
    declared_content_type: str | None = None,
) -> BackgroundItem:
    clean_key = key.strip()
    if not clean_key or len(clean_key) > 40:
        raise ValueError("背景 key 长度必须在 1~40 字符之间")
    with engine.connect() as connection:
        exists = connection.execute(
            select(projects.c.id).where(projects.c.id == project_id)
        ).scalar_one_or_none()
    if exists is None:
        raise NotFound(f"项目不存在：{project_id}")

    data, content_type, width, height, ext = _decode_upload(image_base64, declared_content_type)
    obj_key = background_object_key(project_id, clean_key, ext)
    stored_url = storage.put(obj_key, data, content_type)
    stamp = utcnow()
    meta = {
        "background_key": clean_key,
        "content_type": content_type,
        "width": width,
        "height": height,
        "sha256": hashlib.sha256(data).hexdigest(),
    }

    with engine.begin() as connection:
        existing = (
            connection.execute(
                select(scene_backgrounds).where(
                    scene_backgrounds.c.project_id == project_id,
                    scene_backgrounds.c.key == clean_key,
                )
            )
            .mappings()
            .one_or_none()
        )
        if existing is None:
            bg_id = uuid4()
            connection.execute(
                scene_backgrounds.insert().values(
                    id=bg_id,
                    project_id=project_id,
                    key=clean_key,
                    url=stored_url,
                    width=width,
                    height=height,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
        else:
            bg_id = existing["id"]
            connection.execute(
                update(scene_backgrounds)
                .where(scene_backgrounds.c.id == bg_id)
                .values(url=stored_url, width=width, height=height, updated_at=stamp)
            )
        connection.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="scene_background",
                url=stored_url,
                meta_json=meta,
                created_at=stamp,
                updated_at=stamp,
            )
        )

    return BackgroundItem(
        background_id=bg_id,
        project_id=project_id,
        key=clean_key,
        url=stored_url,
        width=width,
        height=height,
    )


def list_scene_backgrounds(engine: Engine, project_id: UUID) -> list[BackgroundItem]:
    with engine.connect() as connection:
        exists = connection.execute(
            select(projects.c.id).where(projects.c.id == project_id)
        ).scalar_one_or_none()
        if exists is None:
            raise NotFound(f"项目不存在：{project_id}")
        rows = (
            connection.execute(
                select(scene_backgrounds)
                .where(scene_backgrounds.c.project_id == project_id)
                .order_by(scene_backgrounds.c.key)
            )
            .mappings()
            .all()
        )
    return [
        BackgroundItem(
            background_id=row["id"],
            project_id=row["project_id"],
            key=row["key"],
            url=row["url"],
            width=row["width"],
            height=row["height"],
        )
        for row in rows
    ]


def set_character_subtitle_color(
    engine: Engine, character_id: UUID, subtitle_color: str
) -> CharacterStyleResponse:
    color = subtitle_color.upper()
    with engine.begin() as connection:
        row = (
            connection.execute(
                update(characters)
                .where(characters.c.id == character_id)
                .values(subtitle_color=color, updated_at=utcnow())
                .returning(characters.c.id, characters.c.name, characters.c.subtitle_color)
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"角色不存在：{character_id}")
    return CharacterStyleResponse(
        character_id=row["id"],
        name=row["name"],
        subtitle_color=row["subtitle_color"],
    )


def update_shot_puppet_layout(
    engine: Engine, episode_id: UUID, shot_no: int, payload: ShotPuppetPatchRequest
) -> dict:
    with engine.begin() as connection:
        project_id = connection.execute(
            select(episodes.c.project_id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one_or_none()
        if project_id is None:
            raise NotFound(f"剧集不存在：{episode_id}")
        require_no_render(connection, episode_id)
        shot = (
            connection.execute(
                select(shots).where(
                    shots.c.episode_id == episode_id,
                    shots.c.shot_no == shot_no,
                )
            )
            .mappings()
            .one_or_none()
        )
        if shot is None:
            raise NotFound(f"镜头不存在：episode={episode_id}, shot_no={shot_no}")
        values: dict[str, object] = {"updated_at": utcnow()}
        if payload.shot_type is not None:
            values["shot_type"] = payload.shot_type
        if payload.background is not None:
            values["background_key"] = payload.background.strip() or None
        if payload.layers is not None:
            cleaned = _normalize_puppet_layers(payload.layers)
            for layer in sorted(cleaned, key=lambda item: item.character):
                if not (layer.use_rig or layer.part_motion):
                    continue
                character_id = connection.execute(
                    select(characters.c.id)
                    .where(
                        characters.c.project_id == project_id, characters.c.name == layer.character
                    )
                    .with_for_update()
                ).scalar_one_or_none()
                parts = connection.execute(
                    select(character_rigs.c.parts).where(
                        character_rigs.c.character_id == character_id,
                        character_rigs.c.view == layer.view,
                    )
                ).scalar_one_or_none()
                if parts is None:
                    raise ValueError(f"角色“{layer.character}”尚未上传 {layer.view} 部件")
                unknown = layer.part_motion.keys() - {part["name"] for part in parts}
                if unknown:
                    raise ValueError(f"未知部件：{', '.join(sorted(unknown))}")
            values["layers_json"] = [layer.model_dump(mode="json") for layer in cleaned]
        if payload.transition_in is not None:
            values["transition_in"] = payload.transition_in
        if payload.overlay is not None:
            raw_ov = payload.overlay.strip()
            low_ov = raw_ov.lower().replace("-", "_").replace(" ", "_")
            if low_ov in BUILTIN_OVERLAY_KINDS:
                values["overlay"] = low_ov
            elif raw_ov in _OVERLAY_ALIASES:
                values["overlay"] = _OVERLAY_ALIASES[raw_ov]
            elif low_ov in _OVERLAY_ALIASES:
                values["overlay"] = _OVERLAY_ALIASES[low_ov]
            elif raw_ov and "/" not in raw_ov and "\\" not in raw_ov and ".." not in raw_ov:
                values["overlay"] = raw_ov[:40]
            else:
                values["overlay"] = "none"
        if payload.sfx is not None:
            values["sfx_json"] = [item.strip().lower() for item in payload.sfx if item.strip()]
        if payload.props is not None:
            values["props_json"] = [prop.model_dump(mode="json") for prop in payload.props]
        updated = (
            connection.execute(
                update(shots).where(shots.c.id == shot["id"]).values(**values).returning(shots)
            )
            .mappings()
            .one()
        )
        return dict(updated)


MAX_AUDIO_UPLOAD_BYTES = 24 * 1024 * 1024

_AUDIO_EXTS: dict[AllowedAudioMime, str] = {
    "audio/wav": "wav",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
}


def _detect_audio_mime(data: bytes) -> AllowedAudioMime:
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    raise ValueError("仅支持有效的 WAV、MP3、OGG 或 M4A 音频文件")


def _decode_audio_upload(
    audio_base64: str, declared_content_type: AllowedAudioMime | None
) -> tuple[bytes, AllowedAudioMime, str]:
    raw_b64 = audio_base64.strip()
    if raw_b64.startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1].strip()
    try:
        data = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("audio_base64 不是合法的 Base64 编码") from None
    if not data:
        raise ValueError("音频内容不能为空")
    if len(data) > MAX_AUDIO_UPLOAD_BYTES:
        raise ValueError(f"音频体积超过上限 {MAX_AUDIO_UPLOAD_BYTES // (1024 * 1024)} MB")
    detected = _detect_audio_mime(data)
    if declared_content_type and declared_content_type != detected:
        raise ValueError(
            f"声明的 content_type（{declared_content_type}）与实际音频格式（{detected}）不一致"
        )
    return data, detected, _AUDIO_EXTS[detected]


def upload_project_style_ref(
    engine: Engine,
    storage: ObjectStorage,
    project_id: UUID,
    *,
    image_base64: str,
    declared_content_type: str | None = None,
) -> StyleRefUploadResponse:
    with engine.connect() as connection:
        exists = connection.execute(
            select(projects.c.id).where(projects.c.id == project_id)
        ).scalar_one_or_none()
    if exists is None:
        raise NotFound(f"项目不存在：{project_id}")

    data, content_type, width, height, ext = _decode_upload(image_base64, declared_content_type)
    obj_key = f"projects/{project_id}/style/ref.{ext}"
    stored_url = storage.put(obj_key, data, content_type)
    stamp = utcnow()
    with engine.begin() as connection:
        connection.execute(
            update(projects)
            .where(projects.c.id == project_id)
            .values(style_ref_url=stored_url, updated_at=stamp)
        )
        connection.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="style_ref",
                url=stored_url,
                meta_json={
                    "content_type": content_type,
                    "width": width,
                    "height": height,
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
                created_at=stamp,
                updated_at=stamp,
            )
        )
    return StyleRefUploadResponse(
        project_id=project_id,
        style_ref_url=stored_url,
        width=width,
        height=height,
        content_type=content_type,  # type: ignore[arg-type]
    )


def upload_project_bgm(
    engine: Engine,
    storage: ObjectStorage,
    project_id: UUID,
    *,
    audio_base64: str,
    declared_content_type: AllowedAudioMime | None = None,
    volume: float | None = None,
) -> BgmUploadResponse:
    with engine.connect() as connection:
        row = (
            connection.execute(
                select(projects.c.id, projects.c.bgm_volume).where(projects.c.id == project_id)
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"项目不存在：{project_id}")

    data, content_type, ext = _decode_audio_upload(audio_base64, declared_content_type)
    obj_key = f"projects/{project_id}/audio/bgm.{ext}"
    stored_url = storage.put(obj_key, data, content_type)
    stamp = utcnow()
    new_vol = float(volume) if volume is not None else float(row["bgm_volume"] or 0.20)
    with engine.begin() as connection:
        connection.execute(
            update(projects)
            .where(projects.c.id == project_id)
            .values(bgm_url=stored_url, bgm_volume=new_vol, updated_at=stamp)
        )
        connection.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="project_bgm",
                url=stored_url,
                meta_json={
                    "content_type": content_type,
                    "bytes": len(data),
                    "volume": new_vol,
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
                created_at=stamp,
                updated_at=stamp,
            )
        )
    return BgmUploadResponse(
        project_id=project_id,
        bgm_url=stored_url,
        bgm_volume=new_vol,
        content_type=content_type,
        bytes=len(data),
    )


def upload_project_sfx(
    engine: Engine,
    storage: ObjectStorage,
    project_id: UUID,
    key: str,
    *,
    audio_base64: str,
    declared_content_type: AllowedAudioMime | None = None,
) -> SfxUploadResponse:
    clean_key = key.strip().lower()
    if not clean_key or len(clean_key) > 32:
        raise ValueError("音效 key 长度必须在 1~32 字符之间")
    with engine.connect() as connection:
        exists = connection.execute(
            select(projects.c.id).where(projects.c.id == project_id)
        ).scalar_one_or_none()
    if exists is None:
        raise NotFound(f"项目不存在：{project_id}")

    data, content_type, ext = _decode_audio_upload(audio_base64, declared_content_type)
    digest = hashlib.sha256(clean_key.encode("utf-8")).hexdigest()[:12]
    obj_key = f"projects/{project_id}/audio/sfx_{digest}.{ext}"
    stored_url = storage.put(obj_key, data, content_type)
    stamp = utcnow()
    with engine.begin() as connection:
        connection.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="project_sfx",
                url=stored_url,
                meta_json={
                    "sfx_key": clean_key,
                    "content_type": content_type,
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
                created_at=stamp,
                updated_at=stamp,
            )
        )
    return SfxUploadResponse(
        project_id=project_id,
        key=clean_key,
        url=stored_url,
        content_type=content_type,
        bytes=len(data),
    )


def patch_project_settings(
    engine: Engine, project_id: UUID, payload: ProjectSettingsPatchRequest
) -> ProjectSettingsResponse:
    values: dict[str, object] = {"updated_at": utcnow()}
    if payload.render_style is not None:
        values["render_style"] = payload.render_style
    if payload.output_resolution is not None:
        values["output_resolution"] = payload.output_resolution
    if payload.script_format is not None:
        values["script_format"] = payload.script_format
    if payload.bgm_volume is not None:
        values["bgm_volume"] = payload.bgm_volume
    if payload.style_notes is not None:
        values["style_notes"] = payload.style_notes.strip() or None
    with engine.begin() as connection:
        row = (
            connection.execute(
                update(projects)
                .where(projects.c.id == project_id)
                .values(**values)
                .returning(projects)
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"项目不存在：{project_id}")
    return ProjectSettingsResponse(
        project_id=row["id"],
        render_style=row.get("render_style") or "full_image",
        output_resolution=row.get("output_resolution") or "720p",
        script_format=row.get("script_format") or "serial",
        bgm_volume=float(row.get("bgm_volume") if row.get("bgm_volume") is not None else 0.20),
        style_notes=row.get("style_notes"),
        style_ref_url=row.get("style_ref_url"),
        bgm_url=row.get("bgm_url"),
    )


def _upload_named_rgba_asset(
    engine: Engine,
    storage: ObjectStorage,
    project_id: UUID,
    key: str,
    *,
    kind: str,
    key_field: str,
    folder: str,
    image_base64: str,
    declared_content_type: str | None = None,
    auto_cutout: bool = False,
    outline_px: int = 0,
    trim_transparent: bool = True,
    cutout=None,
) -> tuple[str, str, int, int]:
    clean_key = key.strip()
    if (
        not clean_key
        or len(clean_key) > 40
        or "/" in clean_key
        or "\\" in clean_key
        or ".." in clean_key
    ):
        raise ValueError("素材 key 必须在 1~40 字符之间且不得包含路径符号")
    with engine.connect() as connection:
        exists = connection.execute(
            select(projects.c.id).where(projects.c.id == project_id)
        ).scalar_one_or_none()
    if exists is None:
        raise NotFound(f"项目不存在：{project_id}")

    data, content_type, width, height, ext = _decode_upload(image_base64, declared_content_type)
    if auto_cutout:
        if cutout is None:
            raise CutoutError("REMBG_UNAVAILABLE", "当前服务未启用自动抠图")
        data = cutout.remove_background(data)
    if auto_cutout or trim_transparent or outline_px > 0:
        data = add_sticker_outline(
            data,
            outline_px=outline_px,
            trim=trim_transparent or auto_cutout or outline_px > 0,
        )
        content_type, width, height = parse_image_info(data)
        ext = ext_for_content_type(content_type)

    digest = hashlib.sha256(clean_key.encode("utf-8")).hexdigest()[:16]
    obj_key = f"projects/{project_id}/{folder}/{digest}.{ext}"
    stored_url = storage.put(obj_key, data, content_type)
    stamp = utcnow()
    with engine.begin() as connection:
        connection.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind=kind,
                url=stored_url,
                meta_json={
                    key_field: clean_key,
                    "content_type": content_type,
                    "width": width,
                    "height": height,
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
                created_at=stamp,
                updated_at=stamp,
            )
        )
    return clean_key, stored_url, width, height


def upload_project_prop(
    engine: Engine,
    storage: ObjectStorage,
    project_id: UUID,
    key: str,
    *,
    image_base64: str,
    declared_content_type: str | None = None,
    auto_cutout: bool = False,
    outline_px: int = 0,
    trim_transparent: bool = True,
    cutout=None,
) -> PropItem:
    clean_key, url, width, height = _upload_named_rgba_asset(
        engine,
        storage,
        project_id,
        key,
        kind="project_prop",
        key_field="prop_key",
        folder="props",
        image_base64=image_base64,
        declared_content_type=declared_content_type,
        auto_cutout=auto_cutout,
        outline_px=outline_px,
        trim_transparent=trim_transparent,
        cutout=cutout,
    )
    return PropItem(project_id=project_id, key=clean_key, url=url, width=width, height=height)


def list_project_props(engine: Engine, project_id: UUID) -> list[PropItem]:
    with engine.connect() as connection:
        exists = connection.execute(
            select(projects.c.id).where(projects.c.id == project_id)
        ).scalar_one_or_none()
        if exists is None:
            raise NotFound(f"项目不存在：{project_id}")
        rows = connection.execute(
            select(assets.c.url, assets.c.meta_json)
            .where(
                assets.c.project_id == project_id,
                assets.c.kind.in_(("project_sticker", "project_prop", "project_fx")),
            )
            .order_by(assets.c.updated_at, assets.c.id)
        ).all()
    latest: dict[str, PropItem] = {}
    for row in rows:
        meta = row.meta_json or {}
        pkey = str(
            meta.get("sticker_key") or meta.get("prop_key") or meta.get("fx_key") or ""
        ).strip()
        if pkey:
            latest[pkey] = PropItem(
                project_id=project_id,
                key=pkey,
                url=row.url,
                width=int(meta.get("width") or 0),
                height=int(meta.get("height") or 0),
            )
    return [latest[k] for k in sorted(latest)]


def upload_project_sticker(
    engine: Engine,
    storage: ObjectStorage,
    project_id: UUID,
    key: str,
    *,
    image_base64: str,
    declared_content_type: str | None = None,
    auto_cutout: bool = False,
    outline_px: int = 0,
    trim_transparent: bool = False,
    cutout=None,
) -> PropItem:
    clean_key, url, width, height = _upload_named_rgba_asset(
        engine,
        storage,
        project_id,
        key,
        kind="project_sticker",
        key_field="sticker_key",
        folder="stickers",
        image_base64=image_base64,
        declared_content_type=declared_content_type,
        auto_cutout=auto_cutout,
        outline_px=outline_px,
        trim_transparent=trim_transparent,
        cutout=cutout,
    )
    return PropItem(project_id=project_id, key=clean_key, url=url, width=width, height=height)


def upload_project_fx(
    engine: Engine,
    storage: ObjectStorage,
    project_id: UUID,
    key: str,
    *,
    image_base64: str,
    declared_content_type: str | None = None,
    auto_cutout: bool = False,
    outline_px: int = 0,
    trim_transparent: bool = False,
    cutout=None,
) -> FxItem:
    clean_key, url, width, height = _upload_named_rgba_asset(
        engine,
        storage,
        project_id,
        key,
        kind="project_fx",
        key_field="fx_key",
        folder="fx",
        image_base64=image_base64,
        declared_content_type=declared_content_type,
        auto_cutout=auto_cutout,
        outline_px=outline_px,
        trim_transparent=trim_transparent,
        cutout=cutout,
    )
    return FxItem(project_id=project_id, key=clean_key, url=url, width=width, height=height)
