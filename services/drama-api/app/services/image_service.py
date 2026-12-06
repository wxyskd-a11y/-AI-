"""M3 image generation: character reference uploads/renders and per-episode shot images."""

from __future__ import annotations

import base64
import binascii
import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine, case, delete, func, select, update

from app.models.image import (
    CGPromptRefCharacter,
    CGPromptShotItem,
    CharacterRefItem,
    EpisodeCGPromptsResponse,
    ShotImageItem,
)
from app.models.tables import assets, characters, episodes, shots, utcnow
from app.providers.image.base import ImageError, ImageProvider, ImageRequest, ImageResult, RefImage
from app.providers.image.png import ext_for_content_type, parse_image_info
from app.providers.storage.base import ObjectStorage, StorageError, parse_s3_url
from app.services import script_service, storyboard_service
from app.services.image_prompt import (
    MAX_REF_IMAGES,
    build_character_ref_prompt,
    build_chatgpt_cg_prompt,
    build_shot_image_prompt,
    match_shot_characters,
)
from app.services.media_coordination import require_no_render, require_no_video
from app.services.script_service import NotFound

IMAGE_ATTEMPTS = 3  # 1 try + 2 retries, matching M1/M2
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB
CHARACTER_REF_ASPECT_RATIO = "3:4"

CallLogger = Callable[[dict[str, Any]], None]
SleepFn = Callable[[float], None]


def _default_backoff(attempt: int) -> None:
    time.sleep(min(0.4 * (2 ** (attempt - 1)), 3.0))


def character_ref_key(project_id: UUID, character_id: UUID, ext: str) -> str:
    return f"projects/{project_id}/characters/{character_id}/ref.{ext}"


def shot_image_key(project_id: UUID, episode_no: int, shot_no: int, ext: str = "png") -> str:
    return f"projects/{project_id}/episodes/{episode_no:03d}/images/shot_{shot_no:03d}.{ext}"


def _prompt_sha(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def _generate_with_retry(
    provider: ImageProvider,
    request: ImageRequest,
    log: CallLogger,
    *,
    episode_id: UUID | None,
    sleep_fn: SleepFn = _default_backoff,
) -> ImageResult:
    prompt_sha = _prompt_sha(request.prompt)
    last_error = ""
    for attempt in range(1, IMAGE_ATTEMPTS + 1):
        record = {
            "provider": f"image-{provider.name}",
            "model": provider.model,
            "purpose": request.purpose,
            "attempt": attempt,
            "prompt_sha": prompt_sha,
            "episode_id": episode_id,
        }
        try:
            result = provider.generate(request)
        except ImageError as exc:
            last_error = str(exc)
            log({**record, "ok": False, "error": last_error[:500]})
            if not exc.retryable or attempt >= IMAGE_ATTEMPTS:
                raise ImageError(
                    f"生图失败（尝试 {attempt} 次）：{last_error}",
                    retryable=exc.retryable,
                    status_code=exc.status_code,
                ) from None
            sleep_fn(attempt)
            continue
        log(
            {
                **record,
                "ok": True,
                "model": result.model or provider.model,
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.output_tokens,
                "cost_estimate": result.cost_usd,
            }
        )
        return result
    raise ImageError(f"重试 {IMAGE_ATTEMPTS} 次仍失败：{last_error}", retryable=True)


# --------------------------------------------------------------------------- #
# Manual character reference upload (fan-work portraits / official art)
# --------------------------------------------------------------------------- #


@dataclass
class UploadRefOutcome:
    character_id: UUID
    project_id: UUID
    name: str
    ref_image_url: str
    width: int
    height: int
    content_type: str


def upload_character_ref(
    engine: Engine,
    storage: ObjectStorage,
    character_id: UUID,
    *,
    image_base64: str,
    declared_content_type: str | None = None,
) -> UploadRefOutcome:
    with engine.connect() as connection:
        row = (
            connection.execute(select(characters).where(characters.c.id == character_id))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"角色不存在：{character_id}")

    raw_b64 = image_base64.strip()
    if raw_b64.startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1].strip()
    try:
        data = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("image_base64 不是合法的 Base64 编码") from None
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"参考图体积超过上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")

    content_type, width, height = parse_image_info(data)
    if declared_content_type and declared_content_type != content_type:
        raise ValueError(
            f"声明的 content_type（{declared_content_type}）与实际图片格式（{content_type}）不一致"
        )

    ext = ext_for_content_type(content_type)
    project_id = row["project_id"]
    key = character_ref_key(project_id, character_id, ext)
    stored_url = storage.put(key, data, content_type)
    stamp = utcnow()
    meta = {
        "character_id": str(character_id),
        "character_name": row["name"],
        "source": "uploaded",
        "content_type": content_type,
        "width": width,
        "height": height,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    with engine.begin() as connection:
        _remove_character_ref_assets(
            connection, project_id, character_id, stored_url, row.get("ref_image_url")
        )
        connection.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="character_ref",
                url=stored_url,
                meta_json=meta,
                created_at=stamp,
                updated_at=stamp,
            )
        )
        connection.execute(
            update(characters)
            .where(characters.c.id == character_id)
            .values(ref_image_url=stored_url, updated_at=stamp)
        )

    return UploadRefOutcome(
        character_id=character_id,
        project_id=project_id,
        name=row["name"],
        ref_image_url=stored_url,
        width=width,
        height=height,
        content_type=content_type,
    )


# --------------------------------------------------------------------------- #
# Batch AI character reference generation
# --------------------------------------------------------------------------- #


@dataclass
class CharacterRefsOutcome:
    project_id: UUID
    characters: list[CharacterRefItem]
    failed_characters: list[str]
    cost_usd: float
    warnings: list[str] = field(default_factory=list)


def generate_character_refs(
    engine: Engine,
    provider: ImageProvider,
    storage: ObjectStorage,
    project_id: UUID,
    call_logger: CallLogger,
    *,
    character_ids: list[UUID] | None = None,
    overwrite: bool = False,
    sleep_fn: SleepFn = _default_backoff,
) -> CharacterRefsOutcome:
    project = script_service.get_project(engine, project_id)
    if project is None:
        raise NotFound(f"项目不存在：{project_id}")
    cast = script_service.get_characters(engine, project_id)
    if not cast:
        raise ValueError("项目还没有角色，请先调用 /script/outline")

    if character_ids:
        wanted = set(character_ids)
        known = {row["id"] for row in cast}
        missing = [str(cid) for cid in character_ids if cid not in known]
        if missing:
            raise ValueError("指定了不属于本项目的角色：" + "、".join(missing))
        targets = [row for row in cast if row["id"] in wanted]
    else:
        targets = cast

    results: list[CharacterRefItem] = []
    failed: list[str] = []
    warnings: list[str] = []
    total_cost = 0.0

    for char in targets:
        existing_url = char.get("ref_image_url")
        if existing_url and not overwrite:
            results.append(
                CharacterRefItem(
                    character_id=char["id"],
                    name=char["name"],
                    ref_image_url=existing_url,
                    source="existing",
                )
            )
            continue

        compiled_prompt = build_character_ref_prompt(project, char)
        request = ImageRequest(
            prompt=compiled_prompt,
            aspect_ratio=CHARACTER_REF_ASPECT_RATIO,
            purpose="character_ref",
        )
        try:
            rendered = _generate_with_retry(
                provider, request, call_logger, episode_id=None, sleep_fn=sleep_fn
            )
            ext = ext_for_content_type(rendered.content_type)
            key = character_ref_key(project_id, char["id"], ext)
            stored_url = storage.put(key, rendered.data, rendered.content_type)
        except (ImageError, StorageError, ValueError) as exc:
            failed.append(char["name"])
            warnings.append(f"角色“{char['name']}”定妆图生成失败：{exc}")
            results.append(
                CharacterRefItem(
                    character_id=char["id"],
                    name=char["name"],
                    ref_image_url=existing_url,
                    source="failed",
                )
            )
            continue

        total_cost += rendered.cost_usd
        stamp = utcnow()
        meta = {
            "character_id": str(char["id"]),
            "character_name": char["name"],
            "source": "generated",
            "content_type": rendered.content_type,
            "width": rendered.width,
            "height": rendered.height,
            "sha256": hashlib.sha256(rendered.data).hexdigest(),
            "compiled_prompt": compiled_prompt,
            "provider": provider.name,
            "model": rendered.model or provider.model,
        }
        with engine.begin() as connection:
            _remove_character_ref_assets(
                connection, project_id, char["id"], stored_url, existing_url
            )
            connection.execute(
                assets.insert().values(
                    id=uuid4(),
                    project_id=project_id,
                    kind="character_ref",
                    url=stored_url,
                    meta_json=meta,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
            connection.execute(
                update(characters)
                .where(characters.c.id == char["id"])
                .values(ref_image_url=stored_url, updated_at=stamp)
            )
        results.append(
            CharacterRefItem(
                character_id=char["id"],
                name=char["name"],
                ref_image_url=stored_url,
                source="generated",
                width=rendered.width,
                height=rendered.height,
            )
        )

    return CharacterRefsOutcome(
        project_id=project_id,
        characters=results,
        failed_characters=failed,
        cost_usd=round(total_cost, 6),
        warnings=warnings,
    )


# --------------------------------------------------------------------------- #
# Per-episode storyboard shot image generation
# --------------------------------------------------------------------------- #


@dataclass
class EpisodeImagesOutcome:
    episode_id: UUID
    shots: list[ShotImageItem]
    failed_shots: list[int]
    cost_usd: float
    warnings: list[str] = field(default_factory=list)


def generate_episode_images(
    engine: Engine,
    provider: ImageProvider,
    storage: ObjectStorage,
    episode_id: UUID,
    call_logger: CallLogger,
    *,
    shot_nos: list[int] | None = None,
    overwrite: bool = True,
    sleep_fn: SleepFn = _default_backoff,
) -> EpisodeImagesOutcome:
    episode = script_service.get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    project = script_service.get_project(engine, episode["project_id"])
    if project is None:
        raise NotFound(f"项目不存在：{episode['project_id']}")
    rows = storyboard_service.list_shots(engine, episode_id)
    if not rows:
        raise ValueError("这一集还没有分镜，请先调用 /storyboard/split")

    if shot_nos:
        wanted = set(shot_nos)
        known = {row["shot_no"] for row in rows}
        missing = sorted(wanted - known)
        if missing:
            raise ValueError("指定了不存在的镜号：" + "、".join(str(n) for n in missing))
        targets = [row for row in rows if row["shot_no"] in wanted]
    else:
        targets = rows

    cast = script_service.get_characters(engine, project["id"])
    ref_cache: dict[UUID, RefImage | None] = {}
    warnings: list[str] = []
    results: list[ShotImageItem] = []
    failed: list[int] = []
    total_cost = 0.0

    # Advance pending/failed/audio_done -> image_done; never regress rendered.
    finished_status = case(
        (shots.c.status.in_(("pending", "failed", "audio_done")), "image_done"),
        else_=shots.c.status,
    )

    skipped_puppet_nos: list[int] = []
    for shot in targets:
        shot_no = shot["shot_no"]
        existing_url = shot.get("image_url")
        if shot_nos is None and (shot.get("shot_type") or "full_image") == "puppet":
            skipped_puppet_nos.append(shot_no)
            results.append(
                ShotImageItem(
                    shot_no=shot_no,
                    image_url=existing_url,
                    ref_characters=[],
                    status=shot["status"],
                    source="skipped_puppet",
                )
            )
            continue
        matched = match_shot_characters(shot, cast)

        if existing_url and not overwrite:
            results.append(
                ShotImageItem(
                    shot_no=shot_no,
                    image_url=existing_url,
                    ref_characters=[char["name"] for char in matched if char.get("ref_image_url")][
                        :MAX_REF_IMAGES
                    ],
                    status=shot["status"],
                    source="existing",
                )
            )
            continue

        ref_images: list[RefImage] = []
        ref_meta: list[dict[str, str]] = []
        chars_with_ref = [char for char in matched if char.get("ref_image_url")]
        if len(chars_with_ref) > MAX_REF_IMAGES:
            warnings.append(
                f"镜头 {shot_no} 匹配到 {len(chars_with_ref)} 名带参考图角色，"
                f"仅注入前 {MAX_REF_IMAGES} 名"
            )
        for char in chars_with_ref[:MAX_REF_IMAGES]:
            loaded = _load_ref_image(storage, char, ref_cache, warnings, shot_no)
            if loaded is not None:
                ref_images.append(loaded)
                ref_meta.append({"name": char["name"], "ref_image_url": char["ref_image_url"]})

        ref_names = [item["name"] for item in ref_meta]
        compiled_prompt = build_shot_image_prompt(project, shot, matched, ref_names)
        request = ImageRequest(
            prompt=compiled_prompt,
            aspect_ratio=project["aspect_ratio"],
            purpose="shot_image",
            ref_images=ref_images,
        )
        stamp = utcnow()
        try:
            rendered = _generate_with_retry(
                provider, request, call_logger, episode_id=episode_id, sleep_fn=sleep_fn
            )
            ext = ext_for_content_type(rendered.content_type)
            key = shot_image_key(project["id"], episode["episode_no"], shot_no, ext)
            stored_url = storage.put(key, rendered.data, rendered.content_type)
        except (ImageError, StorageError, ValueError) as exc:
            failed.append(shot_no)
            warnings.append(f"镜头 {shot_no} 生图失败：{exc}")
            with engine.begin() as connection:
                current = connection.execute(
                    update(shots)
                    .where(shots.c.id == shot["id"])
                    .values(
                        status=case((shots.c.status == "pending", "failed"), else_=shots.c.status),
                        retry_count=shots.c.retry_count + 1,
                        updated_at=stamp,
                    )
                    .returning(shots.c.status, shots.c.image_url)
                ).one()
            results.append(
                ShotImageItem(
                    shot_no=shot_no,
                    image_url=current.image_url,
                    ref_characters=ref_names,
                    status=current.status,
                    source="failed",
                )
            )
            continue

        total_cost += rendered.cost_usd
        meta = {
            "episode_id": str(episode_id),
            "shot_no": shot_no,
            "aspect_ratio": project["aspect_ratio"],
            "content_mode": project["content_mode"],
            "content_type": rendered.content_type,
            "width": rendered.width,
            "height": rendered.height,
            "compiled_prompt": compiled_prompt,
            "ref_characters": ref_meta,
            "provider": provider.name,
            "model": rendered.model or provider.model,
            "cost_usd": rendered.cost_usd,
        }
        with engine.begin() as connection:
            _remove_shot_image_assets(connection, project["id"], stored_url, existing_url)
            connection.execute(
                assets.insert().values(
                    id=uuid4(),
                    project_id=project["id"],
                    kind="shot_image",
                    url=stored_url,
                    meta_json=meta,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
            status = connection.execute(
                update(shots)
                .where(shots.c.id == shot["id"])
                .values(
                    image_url=stored_url,
                    video_url=None,
                    cost=func.coalesce(shots.c.cost, 0) + rendered.cost_usd,
                    status=finished_status,
                    updated_at=stamp,
                )
                .returning(shots.c.status)
            ).scalar_one()

        results.append(
            ShotImageItem(
                shot_no=shot_no,
                image_url=stored_url,
                width=rendered.width,
                height=rendered.height,
                ref_characters=ref_names,
                status=status,
                source="generated",
            )
        )

    if skipped_puppet_nos:
        warnings.append(
            "混合模式已跳过分层立绘镜头（由 PRTS 立绘+背景合成）：第 "
            + "、".join(str(n) for n in skipped_puppet_nos)
            + " 镜"
        )

    return EpisodeImagesOutcome(
        episode_id=episode_id,
        shots=results,
        failed_shots=failed,
        cost_usd=round(total_cost, 6),
        warnings=warnings,
    )


# --------------------------------------------------------------------------- #
# External CG workflow (ChatGPT Plus prompt pack + manual shot CG upload)
# --------------------------------------------------------------------------- #


@dataclass
class UploadShotImageOutcome:
    episode_id: UUID
    shot_no: int
    image_url: str
    source: str
    width: int
    height: int
    content_type: str
    status: str


def _decode_image_base64(
    image_base64: str, declared_content_type: str | None = None
) -> tuple[bytes, str, int, int]:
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
    return data, content_type, width, height


def _sprite_source_urls_by_character(engine: Engine, project_id: UUID) -> dict[str, str]:
    """Return PRTS/platform direct image URLs keyed by character_id or character_name."""
    mapping: dict[str, str] = {}
    with engine.connect() as connection:
        rows = connection.execute(
            select(assets.c.meta_json)
            .where(
                assets.c.project_id == project_id,
                assets.c.kind == "platform_sprite_import",
            )
            .order_by(assets.c.created_at.desc())
        ).scalars()
        for meta in rows:
            if not isinstance(meta, dict):
                continue
            source_url = (meta.get("source_url") or "").strip()
            if not source_url:
                continue
            cid = str(meta.get("character_id") or "").strip()
            cname = str(meta.get("character_name") or "").strip()
            if cid and cid not in mapping:
                mapping[cid] = source_url
            if cname and cname not in mapping:
                mapping[cname] = source_url
    return mapping


def list_episode_cg_prompts(
    engine: Engine, episode_id: UUID, *, include_all: bool = False
) -> EpisodeCGPromptsResponse:
    episode = script_service.get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    project = script_service.get_project(engine, episode["project_id"])
    if project is None:
        raise NotFound(f"项目不存在：{episode['project_id']}")
    rows = storyboard_service.list_shots(engine, episode_id)
    if not rows:
        raise ValueError("这一集还没有分镜，请先调用 /storyboard/split")

    cast = script_service.get_characters(engine, project["id"])
    source_urls = _sprite_source_urls_by_character(engine, project["id"])

    targets = (
        rows
        if include_all
        else [row for row in rows if (row.get("shot_type") or "full_image") == "full_image"]
    )

    items: list[CGPromptShotItem] = []
    completed = 0
    for shot in targets:
        shot_no = int(shot["shot_no"])
        matched = match_shot_characters(shot, cast)
        ref_chars = [
            CGPromptRefCharacter(
                name=char["name"],
                appearance_prompt=(char.get("appearance_prompt") or "").strip(),
                ref_image_url=char.get("ref_image_url"),
                source_url=source_urls.get(str(char["id"])) or source_urls.get(char["name"]),
            )
            for char in matched
        ]
        has_refs = any(item.source_url or item.ref_image_url for item in ref_chars)
        dialogue_parts = [
            f"{(line.get('speaker') or '').strip()}：{(line.get('text') or '').strip()}"
            for line in (shot.get("dialogue_json") or [])
            if (line.get("text") or "").strip()
        ]
        has_image = bool(shot.get("image_url"))
        if has_image:
            completed += 1
        filename = f"shot_{shot_no:02d}.png" if shot_no < 100 else f"shot_{shot_no:03d}.png"
        items.append(
            CGPromptShotItem(
                shot_no=shot_no,
                scene=shot.get("scene") or "",
                shot_size=shot.get("shot_size") or "medium",
                importance=shot.get("importance") or "mid",
                shot_type=shot.get("shot_type") or "full_image",
                has_image=has_image,
                image_url=shot.get("image_url"),
                suggested_filename=filename,
                dialogue_summary=" / ".join(dialogue_parts),
                visual_prompt=(shot.get("visual_prompt") or "").strip(),
                chatgpt_prompt=build_chatgpt_cg_prompt(
                    project, shot, matched, has_ref_urls=has_refs
                ),
                ref_characters=ref_chars,
            )
        )

    return EpisodeCGPromptsResponse(
        episode_id=episode_id,
        project_id=project["id"],
        drama_title=project["title"],
        episode_no=int(episode["episode_no"]),
        aspect_ratio=project["aspect_ratio"],
        output_resolution=project.get("output_resolution") or "1080p",
        total_shots=len(rows),
        cg_shot_count=len(items),
        completed_cg_count=completed,
        shots=items,
    )


def upload_shot_image(
    engine: Engine,
    storage: ObjectStorage,
    episode_id: UUID,
    shot_no: int,
    *,
    image_base64: str,
    declared_content_type: str | None = None,
    source: str = "chatgpt_plus",
) -> UploadShotImageOutcome:
    episode = script_service.get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    project = script_service.get_project(engine, episode["project_id"])
    if project is None:
        raise NotFound(f"项目不存在：{episode['project_id']}")

    with engine.connect() as connection:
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
        require_no_render(connection, episode_id)
        require_no_video(connection, episode_id)

    data, content_type, width, height = _decode_image_base64(image_base64, declared_content_type)
    ext = ext_for_content_type(content_type)
    key = shot_image_key(project["id"], int(episode["episode_no"]), shot_no, ext)
    stored_url = storage.put(key, data, content_type)
    stamp = utcnow()
    meta = {
        "episode_id": str(episode_id),
        "shot_no": shot_no,
        "aspect_ratio": project["aspect_ratio"],
        "content_mode": project["content_mode"],
        "source": source,
        "content_type": content_type,
        "width": width,
        "height": height,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    finished_status = case(
        (shots.c.status.in_(("pending", "failed", "audio_done")), "image_done"),
        else_=shots.c.status,
    )

    with engine.begin() as connection:
        connection.execute(
            select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one()
        require_no_render(connection, episode_id)
        require_no_video(connection, episode_id)
        _remove_shot_image_assets(connection, project["id"], stored_url, shot.get("image_url"))
        connection.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project["id"],
                kind="shot_image",
                url=stored_url,
                meta_json=meta,
                created_at=stamp,
                updated_at=stamp,
            )
        )
        status = connection.execute(
            update(shots)
            .where(shots.c.id == shot["id"])
            .values(
                image_url=stored_url,
                video_url=None,
                status=finished_status,
                updated_at=stamp,
            )
            .returning(shots.c.status)
        ).scalar_one()

    return UploadShotImageOutcome(
        episode_id=episode_id,
        shot_no=shot_no,
        image_url=stored_url,
        source=source,
        width=width,
        height=height,
        content_type=content_type,
        status=status,
    )


def _load_ref_image(
    storage: ObjectStorage,
    char: dict,
    cache: dict[UUID, RefImage | None],
    warnings: list[str],
    shot_no: int,
) -> RefImage | None:
    cid = char["id"]
    if cid in cache:
        return cache[cid]
    url = char.get("ref_image_url") or ""
    try:
        _, key = parse_s3_url(url)
        data = storage.read(key)
        content_type, _, _ = parse_image_info(data)
    except (StorageError, ValueError) as exc:
        warnings.append(
            f"镜头 {shot_no} 读取角色“{char['name']}”参考图失败，已退回纯文本外貌：{exc}"
        )
        cache[cid] = None
        return None
    ref = RefImage(name=char["name"], data=data, content_type=content_type)
    cache[cid] = ref
    return ref


def _remove_character_ref_assets(
    connection,
    project_id: UUID,
    character_id: UUID,
    url: str,
    previous_url: str | None,
) -> None:
    urls = {url}
    if previous_url:
        urls.add(previous_url)
    # Remove matching URL rows plus any prior asset tagged with this character_id.
    rows = connection.execute(
        select(assets.c.id, assets.c.url, assets.c.meta_json).where(
            assets.c.project_id == project_id,
            assets.c.kind == "character_ref",
        )
    ).all()
    to_delete = [
        row.id
        for row in rows
        if row.url in urls
        or (
            isinstance(row.meta_json, dict)
            and row.meta_json.get("character_id") == str(character_id)
        )
    ]
    if to_delete:
        connection.execute(delete(assets).where(assets.c.id.in_(to_delete)))


def _remove_shot_image_assets(
    connection, project_id: UUID, url: str, previous_url: str | None
) -> None:
    urls = (url, previous_url) if previous_url else (url,)
    connection.execute(
        delete(assets).where(
            assets.c.project_id == project_id,
            assets.c.kind == "shot_image",
            assets.c.url.in_(urls),
        )
    )


__all__ = [
    "CHARACTER_REF_ASPECT_RATIO",
    "CharacterRefsOutcome",
    "EpisodeImagesOutcome",
    "IMAGE_ATTEMPTS",
    "MAX_UPLOAD_BYTES",
    "UploadRefOutcome",
    "UploadShotImageOutcome",
    "character_ref_key",
    "generate_character_refs",
    "generate_episode_images",
    "list_episode_cg_prompts",
    "shot_image_key",
    "upload_character_ref",
    "upload_shot_image",
]
