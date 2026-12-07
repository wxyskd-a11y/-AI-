"""Prepare, run and publish M4 episode renders."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, select, update

from app.models.render import EditAsset, EditMode, RenderResult, RenderTaskResponse
from app.models.rig import RigRead
from app.models.script import CharacterLayer, expression_for
from app.models.tables import (
    assets,
    character_rigs,
    character_sprites,
    characters,
    episodes,
    image_tasks,
    projects,
    render_tasks,
    scene_backgrounds,
    shots,
    utcnow,
    voice_tasks,
)
from app.providers.storage.base import ObjectStorage, StorageError, parse_s3_url
from app.providers.video.base import MAX_CLIP_BYTES
from app.services.compositor import PropLayerSpec, PuppetCue, PuppetLayerSpec, PuppetShotSpec
from app.services.final_review import enqueue as enqueue_final_review
from app.services.media_coordination import ACTIVE, EpisodeBusy, require_no_video, worker_lock
from app.services.render_media import (
    FPS,
    Caption,
    RenderedFiles,
    RenderError,
    RenderShot,
    frame_count,
    render_files,
    resolution_for,
)
from app.services.script_service import NotFound

logger = logging.getLogger(__name__)
MAX_SHOTS = 240
MAX_SECONDS = 900
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_AUDIO_BYTES = 32 * 1024 * 1024
WORKER_LOCK = 730004


@dataclass(frozen=True)
class RenderInput:
    project_id: UUID
    episode_no: int
    aspect: str
    shot_ids: list[UUID]
    timeline: list[RenderShot]
    output_resolution: str = "720p"
    bgm_url: str | None = None
    bgm_volume: float = 0.20
    sfx_urls: dict[str, str] = ()  # type: ignore[assignment]


def _read_timeline(
    connection: Connection,
    episode_id: UUID,
    *,
    library_dir: str = "/data/library",
    fx_mode: str = "custom_only",
) -> RenderInput:
    episode = connection.execute(
        select(
            episodes.c.episode_no,
            episodes.c.project_id,
            projects.c.aspect_ratio,
            projects.c.output_resolution,
            projects.c.bgm_url,
            projects.c.bgm_volume,
        )
        .join(projects, projects.c.id == episodes.c.project_id)
        .where(episodes.c.id == episode_id)
    ).one_or_none()
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    rows = (
        connection.execute(
            select(shots)
            .where(shots.c.episode_id == episode_id)
            .order_by(shots.c.shot_no)
            .limit(MAX_SHOTS + 1)
        )
        .mappings()
        .all()
    )
    if not rows:
        raise ValueError("该集没有分镜，请先生成分镜")
    if len(rows) > MAX_SHOTS:
        raise ValueError(f"单集渲染最多支持 {MAX_SHOTS} 个镜头")

    char_rows = (
        connection.execute(
            select(characters.c.id, characters.c.name, characters.c.subtitle_color).where(
                characters.c.project_id == episode.project_id
            )
        )
        .mappings()
        .all()
    )
    char_by_name = {c["name"]: c for c in char_rows}
    color_by_speaker = {
        c["name"]: c["subtitle_color"] for c in char_rows if c.get("subtitle_color")
    }

    has_puppet = any((row.get("shot_type") or "full_image") == "puppet" for row in rows)
    bg_by_key: dict[str, str] = {}
    sprites_by_char_view: dict[tuple[UUID, str], dict[tuple[str, str], str]] = {}
    rigs: dict[tuple[UUID, str], RigRead] = {}
    if has_puppet:
        if any(
            layer.get("use_rig") or layer.get("part_motion")
            for row in rows
            for layer in row.get("layers_json") or []
        ):
            for entry in connection.execute(
                select(character_rigs).where(character_rigs.c.project_id == episode.project_id)
            ).mappings():
                rigs[(entry["character_id"], entry["view"])] = RigRead.model_validate(entry)
        for bg in (
            connection.execute(
                select(scene_backgrounds.c.key, scene_backgrounds.c.url).where(
                    scene_backgrounds.c.project_id == episode.project_id
                )
            )
            .mappings()
            .all()
        ):
            bg_by_key[bg["key"]] = bg["url"]
        for sp in (
            connection.execute(
                select(
                    character_sprites.c.character_id,
                    character_sprites.c.expression,
                    character_sprites.c.view,
                    character_sprites.c.variant,
                    character_sprites.c.url,
                ).where(character_sprites.c.project_id == episode.project_id)
            )
            .mappings()
            .all()
        ):
            bucket = sprites_by_char_view.setdefault((sp["character_id"], sp["view"]), {})
            bucket[(sp["expression"], sp["variant"])] = sp["url"]

    missing = [
        row["shot_no"]
        for row in rows
        if ((row.get("shot_type") or "full_image") != "puppet" and not row["image_url"])
        or (
            not row["audio_url"]
            and (
                (row["narration"] or "").strip()
                or any((line.get("text") or "").strip() for line in row["dialogue_json"] or [])
            )
        )
    ]
    if missing:
        numbers = "、".join(map(str, missing))
        raise ValueError(f"镜头缺少图片或有台词但无配音：{numbers}")

    spoken_urls = {row["audio_url"] for row in rows if row["audio_url"]}
    metadata = (
        connection.execute(
            select(assets.c.url, assets.c.meta_json)
            .where(
                assets.c.project_id == episode.project_id,
                assets.c.kind == "shot_audio",
                assets.c.url.in_(spoken_urls),
            )
            .order_by(assets.c.updated_at, assets.c.id)
        ).all()
        if spoken_urls
        else []
    )
    by_url = {item.url: item.meta_json for item in metadata}
    prop_urls: dict[str, str] = {}
    fx_urls: dict[str, str] = {}
    custom_rows = connection.execute(
        select(assets.c.kind, assets.c.url, assets.c.meta_json)
        .where(
            assets.c.project_id == episode.project_id,
            assets.c.kind.in_(("project_sticker", "project_prop", "project_fx")),
        )
        .order_by(assets.c.updated_at, assets.c.id)
    ).all()
    for item in custom_rows:
        meta = item.meta_json or {}
        if item.kind == "project_sticker" and meta.get("sticker_key"):
            k = str(meta["sticker_key"])
            prop_urls[k] = item.url
            fx_urls[k] = item.url
        elif item.kind == "project_prop" and meta.get("prop_key"):
            prop_urls[str(meta["prop_key"])] = item.url
        elif item.kind == "project_fx" and meta.get("fx_key"):
            fx_urls[str(meta["fx_key"])] = item.url
    timeline: list[RenderShot] = []
    for row in rows:
        number = row["shot_no"]
        seconds = float(row["duration_sec"] or 4)
        cues: list[Caption] = []
        puppet_cues: list[PuppetCue] = []
        dialogue_lines = row["dialogue_json"] or []
        dialogue_cursor = 0
        if row["audio_url"]:
            meta = by_url.get(row["audio_url"])
            if (
                not meta
                or meta.get("episode_id") != str(episode_id)
                or meta.get("shot_no") != number
                or not meta.get("segments")
            ):
                raise ValueError(f"镜头 {number} 缺少 M2 字幕时间轴，请重新配音")
            try:
                audio_seconds = float(meta["audio_duration_sec"])
                if not math.isfinite(audio_seconds) or audio_seconds <= 0:
                    raise ValueError
                seconds = max(seconds, audio_seconds)
                for segment in meta["segments"]:
                    start, end = float(segment["start"]), float(segment["end"])
                    spoken = segment["text"].strip()
                    if not (0 <= start < end <= audio_seconds + 0.001) or not spoken:
                        raise ValueError
                    speaker = segment.get("speaker")
                    color = color_by_speaker.get(speaker) if speaker else None
                    cues.append(Caption(start, end, spoken, speaker=speaker, color=color))
                    if speaker and speaker != "旁白":
                        expr = None
                        if dialogue_cursor < len(dialogue_lines):
                            dline = dialogue_lines[dialogue_cursor]
                            dialogue_cursor += 1
                            expr = dline.get("expression") or expression_for(dline.get("emotion"))
                        puppet_cues.append(PuppetCue(start, end, speaker, expr or "neutral"))
                if any(
                    first.end > second.start for first, second in zip(cues, cues[1:], strict=False)
                ):
                    raise ValueError
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"镜头 {number} 的字幕时间轴无效，请重新配音") from exc
        if not math.isfinite(seconds) or not 0 < seconds <= MAX_SECONDS:
            raise ValueError(f"镜头 {number} 的时长超出渲染范围")
        wants_video = row["importance"] == "high" and row["render_mode"] == "ai_video"

        puppet_spec: PuppetShotSpec | None = None
        if (row.get("shot_type") or "full_image") == "puppet":
            bg_key = row.get("background_key") or row.get("scene") or ""
            bg_url = bg_by_key.get(bg_key)
            if not bg_url:
                raise ValueError(f"镜头 {number} 缺少背景图：{bg_key or '未指定'}")
            layer_specs: list[PuppetLayerSpec] = []
            for raw_layer in row.get("layers_json") or []:
                char_name = raw_layer.get("character") or ""
                char_row = char_by_name.get(char_name)
                if char_row is None:
                    raise ValueError(f"镜头 {number} 引用了未知角色：{char_name}")
                view = raw_layer.get("view") or "front"
                sprite_map = sprites_by_char_view.get((char_row["id"], view))
                if not sprite_map and view == "back":
                    sprite_map = sprites_by_char_view.get((char_row["id"], "front"))
                rig = None
                motion = {}
                if raw_layer.get("use_rig") or raw_layer.get("part_motion"):
                    rig = rigs.get((char_row["id"], view))
                    if rig is None:
                        raise ValueError(f"镜头 {number} 的角色“{char_name}”尚未上传 {view} 部件")
                    motion = CharacterLayer.model_validate(raw_layer).part_motion
                    unknown = motion.keys() - {part.name for part in rig.parts}
                    if unknown:
                        raise ValueError(
                            f"镜头 {number} 引用了未知部件：{', '.join(sorted(unknown))}"
                        )
                elif not sprite_map:
                    raise ValueError(f"镜头 {number} 的角色“{char_name}”尚未上传立绘")
                layer_specs.append(
                    PuppetLayerSpec(
                        character=char_name,
                        position=raw_layer.get("position") or "center",
                        view=view,
                        default_expression=raw_layer.get("expression") or "neutral",
                        scale=float(raw_layer.get("scale") or 1.0),
                        enter=raw_layer.get("enter") or "none",
                        flip=bool(raw_layer.get("flip", False)),
                        sprites=dict(sprite_map or {}),
                        rig=rig,
                        part_motion=motion,
                        anchor=raw_layer.get("anchor") or "auto",
                        steady=raw_layer.get("steady") is True,
                        action=str(raw_layer.get("action") or "none"),
                        fx=tuple(
                            str(f).strip() for f in (raw_layer.get("fx") or []) if str(f).strip()
                        ),
                    )
                )
            prop_specs = tuple(
                PropLayerSpec(
                    key=str(p.get("key") or "").strip(),
                    target=(str(p["target"]).strip() if p.get("target") else None),
                    slot=str(p.get("slot") or "hand"),
                    offset_x=float(p.get("offset_x") or 0.0),
                    offset_y=float(p.get("offset_y") or 0.0),
                    scale=float(p.get("scale") or 0.28),
                    rotation=float(p.get("rotation") or 0.0),
                    enter=str(p.get("enter") or "pop"),
                    motion=str(p.get("motion") or "none"),
                    start_sec=float(p.get("start_sec") or 0.0),
                    end_sec=(float(p["end_sec"]) if p.get("end_sec") is not None else None),
                    z_order=str(p.get("z_order") or "front"),
                )
                for p in (row.get("props_json") or [])
                if isinstance(p, dict) and str(p.get("key") or "").strip()
            )
            puppet_spec = PuppetShotSpec(
                background_url=bg_url,
                layers=tuple(layer_specs),
                cues=tuple(puppet_cues),
                transition_in=row.get("transition_in") or "cut",
                overlay=row.get("overlay") or "none",
                props=prop_specs,
                prop_urls=prop_urls,
                fx_urls=fx_urls,
                library_dir=library_dir,
                fx_mode=fx_mode,
            )

        timeline.append(
            RenderShot(
                number,
                frame_count(seconds),
                row["motion_preset"] or "static",
                row["image_url"],
                row["audio_url"],
                tuple(cues),
                video_url=row["video_url"] if wants_video else None,
                wants_video=wants_video,
                puppet=puppet_spec,
                sfx=tuple(row.get("sfx_json") or ()),
            )
        )
    if sum(item.frames for item in timeline) > MAX_SECONDS * FPS:
        raise ValueError(f"单集实际时长不能超过 {MAX_SECONDS} 秒")

    sfx_urls: dict[str, str] = {}
    if any(item.sfx for item in timeline):
        sfx_rows = connection.execute(
            select(assets.c.url, assets.c.meta_json)
            .where(assets.c.project_id == episode.project_id, assets.c.kind == "project_sfx")
            .order_by(assets.c.updated_at, assets.c.id)
        ).all()
        for item in sfx_rows:
            skey = (item.meta_json or {}).get("sfx_key")
            if skey:
                sfx_urls[str(skey).lower()] = item.url

    return RenderInput(
        episode.project_id,
        episode.episode_no,
        episode.aspect_ratio,
        [row["id"] for row in rows],
        timeline,
        output_resolution=episode.output_resolution or "720p",
        bgm_url=episode.bgm_url,
        bgm_volume=float(episode.bgm_volume if episode.bgm_volume is not None else 0.20),
        sfx_urls=sfx_urls,
    )


def submit(engine: Engine, episode_id: UUID, edit_mode: EditMode = "direct") -> RenderTaskResponse:
    with engine.begin() as connection:
        episode = connection.execute(
            select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one_or_none()
        if episode is None:
            raise NotFound(f"剧集不存在：{episode_id}")
        active = (
            connection.execute(
                select(render_tasks).where(
                    render_tasks.c.episode_id == episode_id, render_tasks.c.status.in_(ACTIVE)
                )
            )
            .mappings()
            .one_or_none()
        )
        if active is not None:
            if active["edit_mode"] != edit_mode:
                raise EpisodeBusy("当前渲染任务使用了另一种剪辑模式")
            return RenderTaskResponse.model_validate(active)
        require_no_video(connection, episode_id)
        for table in (voice_tasks, image_tasks):
            if (
                connection.execute(
                    select(table.c.id)
                    .where(table.c.episode_id == episode_id, table.c.status.in_(ACTIVE))
                    .limit(1)
                ).scalar_one_or_none()
                is not None
            ):
                raise EpisodeBusy("请等待本集配音和生图任务完成后再渲染")
        _read_timeline(connection, episode_id)
        now = utcnow()
        row = (
            connection.execute(
                render_tasks.insert()
                .values(
                    id=uuid4(),
                    episode_id=episode_id,
                    status="queued",
                    edit_mode=edit_mode,
                    created_at=now,
                    updated_at=now,
                )
                .returning(render_tasks)
            )
            .mappings()
            .one()
        )
        return RenderTaskResponse.model_validate(row)


def get(engine: Engine, task_id: UUID) -> RenderTaskResponse:
    with engine.connect() as connection:
        row = (
            connection.execute(select(render_tasks).where(render_tasks.c.id == task_id))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"渲染任务不存在：{task_id}")
    return RenderTaskResponse.model_validate(row)


class RenderWorker:
    def __init__(
        self,
        engine: Engine,
        storage: ObjectStorage,
        renderer: Callable[..., RenderedFiles] = render_files,
        *,
        final_review_enabled: bool = False,
        library_dir: str = "/data/library",
        fx_mode: str = "custom_only",
    ):
        self.engine = engine
        self.storage = storage
        self.renderer = renderer
        self.final_review_enabled = final_review_enabled
        self.library_dir = library_dir
        self.fx_mode = fx_mode

    def _read_asset(self, url: str) -> bytes:
        try:
            _, key = parse_s3_url(url)
        except ValueError as exc:
            raise StorageError("非法的对象存储地址") from exc
        if self.storage.url_for(key) != url:
            raise StorageError("镜头产物不在当前配置的桶中")
        data = self.storage.read(key)
        suffix = Path(key).suffix.lower()
        limit = {
            ".wav": MAX_AUDIO_BYTES,
            ".mp3": MAX_AUDIO_BYTES,
            ".ogg": MAX_AUDIO_BYTES,
            ".m4a": MAX_AUDIO_BYTES,
            ".mp4": MAX_CLIP_BYTES,
        }.get(suffix, MAX_IMAGE_BYTES)
        if not data or len(data) > limit:
            raise RenderError("INVALID_RENDER_MEDIA")
        return data

    def _render(
        self, task_id: UUID, episode_id: UUID, editing: bool = False
    ) -> tuple[RenderInput, RenderResult]:
        with self.engine.connect() as connection:
            source = _read_timeline(
                connection, episode_id, library_dir=self.library_dir, fx_mode=self.fx_mode
            )
        prefix = f"projects/{source.project_id}/episodes/{source.episode_no:03d}/renders/{task_id}"
        with TemporaryDirectory(prefix="drama-render-") as workdir:
            needs_m8 = (
                source.output_resolution != "720p"
                or source.bgm_url is not None
                or any(item.sfx for item in source.timeline)
            )
            if needs_m8:
                rendered = self.renderer(
                    Path(workdir),
                    source.timeline,
                    source.aspect,
                    self._read_asset,
                    output_resolution=source.output_resolution,
                    bgm_url=source.bgm_url,
                    bgm_volume=source.bgm_volume,
                    sfx_urls=source.sfx_urls,
                    **({"editing": True} if editing else {}),
                )
            else:
                rendered = self.renderer(
                    Path(workdir),
                    source.timeline,
                    source.aspect,
                    self._read_asset,
                    **({"editing": True} if editing else {}),
                )
            subtitle_url = self.storage.put(
                f"{prefix}/episode.srt", rendered.subtitle.read_bytes(), "text/plain"
            )
            video_url = self.storage.put(
                f"{prefix}/episode.mp4", rendered.video.read_bytes(), "video/mp4"
            )
            edit_assets = upload_edit_assets(self.storage, prefix, rendered)
        width, height = resolution_for(source.aspect, source.output_resolution)
        return source, RenderResult(
            video_url=video_url,
            subtitle_url=subtitle_url,
            width=width,
            height=height,
            fps=FPS,
            duration_sec=round(sum(item.frames for item in source.timeline) / FPS, 3),
            shot_count=len(source.timeline),
            subtitle_count=rendered.subtitle_count,
            video_shot_count=rendered.video_shot_count,
            fallback_shot_nos=list(rendered.fallback_shot_nos),
            edit_assets=edit_assets,
        )

    def run_once(self) -> bool:
        with worker_lock(self.engine, WORKER_LOCK) as acquired:
            if not acquired:
                return False
            with self.engine.begin() as connection:
                connection.execute(
                    update(render_tasks)
                    .where(render_tasks.c.status == "running")
                    .values(status="failed", error_code="RENDER_INTERRUPTED", updated_at=utcnow())
                )
                task_id = connection.execute(
                    select(render_tasks.c.id)
                    .where(render_tasks.c.status == "queued")
                    .order_by(render_tasks.c.created_at, render_tasks.c.id)
                    .limit(1)
                ).scalar_one_or_none()
                if task_id is None:
                    return False
                claimed = connection.execute(
                    update(render_tasks)
                    .where(render_tasks.c.id == task_id)
                    .values(status="running", updated_at=utcnow())
                    .returning(render_tasks.c.episode_id, render_tasks.c.edit_mode)
                ).one_or_none()
                if claimed is None:
                    return True
                episode_id, mode = claimed
            try:
                source, result = self._render(task_id, episode_id, mode == "capcut")
                self._publish(task_id, episode_id, source, result, mode)
            except Exception as exc:
                if isinstance(exc, RenderError):
                    code = exc.code
                elif isinstance(exc, StorageError):
                    code = "RENDER_STORAGE_ERROR"
                elif isinstance(exc, NotFound | ValueError):
                    code = "INVALID_RENDER_MEDIA"
                else:
                    code = "RENDER_FAILED"
                logger.exception("Render task %s failed", task_id)
                with self.engine.begin() as connection:
                    connection.execute(
                        update(render_tasks)
                        .where(render_tasks.c.id == task_id)
                        .values(status="failed", error_code=code, updated_at=utcnow())
                    )
            return True

    def _publish(
        self,
        task_id: UUID,
        episode_id: UUID,
        source: RenderInput,
        result: RenderResult,
        edit_mode: EditMode = "direct",
    ) -> None:
        stamp = utcnow()
        result_data = result.model_dump(mode="json")
        if self.final_review_enabled:
            result_data["review_path"] = f"/final-review?render_task_id={task_id}"
        with self.engine.begin() as connection:
            episode = connection.execute(
                select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
            ).scalar_one_or_none()
            if episode is None:
                raise NotFound("剧集已删除")
            connection.execute(
                assets.insert(),
                [
                    {
                        "id": uuid4(),
                        "project_id": source.project_id,
                        "kind": kind,
                        "url": url,
                        "meta_json": {
                            "episode_id": str(episode_id),
                            "task_id": str(task_id),
                            "duration_sec": result.duration_sec,
                        },
                        "created_at": stamp,
                        "updated_at": stamp,
                    }
                    for kind, url in (
                        ("episode_video", result.video_url),
                        ("episode_subtitle", result.subtitle_url),
                    )
                ],
            )
            connection.execute(
                update(shots)
                .where(shots.c.id.in_(source.shot_ids))
                .values(status="rendered", updated_at=stamp)
            )
            connection.execute(
                update(episodes)
                .where(episodes.c.id == episode_id)
                .values(status="rendered", updated_at=stamp)
            )
            connection.execute(
                update(render_tasks)
                .where(render_tasks.c.id == task_id)
                .values(status="completed", result=result_data, updated_at=stamp)
            )
            if self.final_review_enabled:
                enqueue_final_review(connection, task_id, episode_id, editing=edit_mode == "capcut")


def upload_edit_assets(
    storage: ObjectStorage, prefix: str, rendered: RenderedFiles
) -> list[EditAsset]:
    result = []
    for item in rendered.edit_files:
        name = item.path.name
        media_type = "video/mp4" if item.kind == "shot" else "audio/wav"
        url = storage.put(f"{prefix}/edit/{name}", item.path.read_bytes(), media_type)
        start = round(item.start_frame * 1_000_000 / FPS)
        end = round((item.start_frame + item.frames) * 1_000_000 / FPS)
        result.append(
            EditAsset(kind=item.kind, name=name, url=url, start_us=start, duration_us=end - start)
        )
    return result
