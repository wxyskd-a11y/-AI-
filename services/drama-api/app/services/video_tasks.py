"""Queue and persist M5 upgrades without modifying the static fallback."""

from __future__ import annotations

import json
import logging
import math
import subprocess
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from sqlalchemy import Engine, func, select, update

from app.models.tables import (
    assets,
    episodes,
    image_tasks,
    projects,
    shots,
    utcnow,
    video_tasks,
    voice_tasks,
)
from app.models.video import VideoEpisodeResult, VideoShotResult, VideoTaskResponse
from app.providers.storage.base import ObjectStorage, StorageError, parse_s3_url
from app.providers.video.base import (
    MAX_CLIP_SECONDS,
    VideoError,
    VideoProvider,
    VideoRequest,
    VideoResult,
    has_mp4_header,
)
from app.rules import high_limit
from app.services.media_coordination import ACTIVE, EpisodeBusy, require_no_render, worker_lock
from app.services.script_service import NotFound

logger = logging.getLogger(__name__)
WORKER_LOCK = 730005
MAX_UPGRADES = 12
MAX_IMAGE_BYTES = 10 * 1024 * 1024
ATTEMPTS = 3


def submit(engine: Engine, episode_id: UUID, overwrite: bool = False) -> VideoTaskResponse:
    with engine.begin() as db:
        episode = db.execute(
            select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one_or_none()
        if episode is None:
            raise NotFound(f"剧集不存在：{episode_id}")
        active = (
            db.execute(
                select(video_tasks).where(
                    video_tasks.c.episode_id == episode_id, video_tasks.c.status.in_(ACTIVE)
                )
            )
            .mappings()
            .one_or_none()
        )
        if active is not None:
            if active["overwrite"] != overwrite:
                raise EpisodeBusy("已有参数不同的视频升级任务，请等待它结束")
            return VideoTaskResponse.model_validate(active)
        require_no_render(db, episode_id)
        for table in (image_tasks, voice_tasks):
            if (
                db.execute(
                    select(table.c.id)
                    .where(table.c.episode_id == episode_id, table.c.status.in_(ACTIVE))
                    .limit(1)
                ).scalar_one_or_none()
                is not None
            ):
                raise EpisodeBusy("请等待配音和分镜生图任务完成")
        if (
            db.execute(
                select(shots.c.id).where(shots.c.episode_id == episode_id).limit(1)
            ).scalar_one_or_none()
            is None
        ):
            raise ValueError("请先生成剧集分镜")
        now = utcnow()
        task = (
            db.execute(
                video_tasks.insert()
                .values(
                    id=uuid4(),
                    episode_id=episode_id,
                    status="queued",
                    overwrite=overwrite,
                    created_at=now,
                    updated_at=now,
                )
                .returning(video_tasks)
            )
            .mappings()
            .one()
        )
        return VideoTaskResponse.model_validate(task)


def get(engine: Engine, task_id: UUID) -> VideoTaskResponse:
    with engine.connect() as db:
        task = (
            db.execute(select(video_tasks).where(video_tasks.c.id == task_id))
            .mappings()
            .one_or_none()
        )
    if task is None:
        raise NotFound(f"视频升级任务不存在：{task_id}")
    return VideoTaskResponse.model_validate(task)


def inspect_clip(data: bytes) -> float:
    if not has_mp4_header(data):
        raise VideoError("INVALID_VIDEO_CLIP")
    with TemporaryDirectory(prefix="drama-video-check-") as workdir:
        clip = Path(workdir) / "clip.mp4"
        clip.write_bytes(data)
        try:
            raw = subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-f",
                    "mov",
                    "-protocol_whitelist",
                    "file",
                    "-select_streams",
                    "V:0",
                    "-show_entries",
                    "stream=width,height,duration",
                    "-of",
                    "json",
                    str(clip),
                ],
                timeout=15,
                stderr=subprocess.PIPE,
            )
            stream = json.loads(raw)["streams"][0]
            duration = float(stream["duration"])
            width, height = int(stream["width"]), int(stream["height"])
            if not (
                0 < duration <= MAX_CLIP_SECONDS + 0.5
                and 0 < width <= 3840
                and 0 < height <= 3840
                and width * height <= 8_294_400
            ):
                raise ValueError
            return duration
        except FileNotFoundError as exc:
            raise VideoError("FFPROBE_UNAVAILABLE") from exc
        except (ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as exc:
            raise VideoError("INVALID_VIDEO_CLIP") from exc


def _usage(value: VideoResult | VideoError | None) -> dict:
    cost = value.cost_usd if value else 0
    if not math.isfinite(cost) or not 0 <= cost < 100_000_000:
        cost = 0
    return {
        "cost_estimate": cost,
        "prompt_tokens": max(0, min(value.input_units, 2_147_483_647)) if value else 0,
        "completion_tokens": max(0, min(value.output_units, 2_147_483_647)) if value else 0,
    }


class VideoWorker:
    def __init__(
        self,
        engine: Engine,
        storage: ObjectStorage,
        provider: VideoProvider,
        call_logger: Callable[[dict], None],
        probe: Callable[[bytes], float] = inspect_clip,
    ):
        self.engine, self.storage, self.provider = engine, storage, provider
        self.call_logger, self.probe = call_logger, probe

    def _read_image(self, url: str) -> bytes:
        try:
            _, key = parse_s3_url(url)
        except ValueError as exc:
            raise StorageError("非法的图片地址") from exc
        if self.storage.url_for(key) != url:
            raise StorageError("图片不在配置的桶中")
        data = self.storage.read(key)
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise VideoError("INVALID_VIDEO_SOURCE")
        return data

    def _generate(
        self,
        request: VideoRequest,
        episode_id: UUID,
    ) -> tuple[VideoResult | None, float, float, str | None]:
        spent = 0.0
        for attempt in range(1, ATTEMPTS + 1):
            result = None
            error = None
            duration = 0.0
            try:
                result = self.provider.generate(request)
                duration = self.probe(result.data)
            except VideoError as exc:
                error = exc
            except Exception:
                logger.exception("Video adapter failed for episode %s", episode_id)
                error = VideoError("VIDEO_PROVIDER_FAILED")
            usage = _usage(result if result is not None else error)
            spent += usage["cost_estimate"]
            self.call_logger(
                {
                    **usage,
                    "episode_id": episode_id,
                    "purpose": "shot_video",
                    "provider": f"video-{self.provider.name}",
                    "model": self.provider.model,
                    "attempt": attempt,
                    "ok": error is None,
                    "error": error.code if error else None,
                }
            )
            if error is None:
                return result, duration, spent, None
            if not error.retryable or attempt == ATTEMPTS:
                return None, 0, spent, error.code
        raise AssertionError("No video attempt executed")

    def _upgrade(self, task, episode, shot) -> tuple[VideoShotResult, float]:
        number = shot["shot_no"]
        previous = shot["video_url"]
        if previous and not task["overwrite"]:
            return VideoShotResult(shot_no=number, status="existing", video_url=previous), 0

        spent = 0.0
        code = "VIDEO_SOURCE_MISSING"
        if shot["image_url"]:
            try:
                image = self._read_image(shot["image_url"])
                request = VideoRequest(
                    image=image,
                    prompt="\n".join(filter(None, (shot["visual_prompt"], shot["camera_move"]))),
                    aspect_ratio=episode.aspect_ratio,
                    duration_sec=min(MAX_CLIP_SECONDS, max(1, float(shot["duration_sec"] or 4))),
                )
                result, duration, spent, code = self._generate(request, task["episode_id"])
                if result is not None:
                    bucket_key = (
                        f"projects/{episode.project_id}/episodes/{episode.episode_no:03d}"
                        f"/videos/{task['id']}/shot_{number:03d}.mp4"
                    )
                    url = self.storage.put(bucket_key, result.data, "video/mp4")
                    self._persist(episode, shot, task, url, duration, spent)
                    return VideoShotResult(shot_no=number, status="generated", video_url=url), spent
            except VideoError as exc:
                code = exc.code
            except StorageError:
                code = "VIDEO_STORAGE_ERROR"

        if spent:
            with self.engine.begin() as db:
                db.execute(
                    update(shots)
                    .where(shots.c.id == shot["id"])
                    .values(cost=func.coalesce(shots.c.cost, 0) + spent, updated_at=utcnow())
                )
        return VideoShotResult(
            shot_no=number,
            status="existing" if previous else "fallback",
            video_url=previous,
            error_code=code,
        ), spent

    def _persist(self, episode, shot, task, url: str, duration: float, spent: float) -> None:
        now = utcnow()
        with self.engine.begin() as db:
            db.execute(
                assets.insert().values(
                    id=uuid4(),
                    project_id=episode.project_id,
                    kind="shot_video",
                    url=url,
                    meta_json={
                        "episode_id": str(task["episode_id"]),
                        "shot_no": shot["shot_no"],
                        "task_id": str(task["id"]),
                        "source_image_url": shot["image_url"],
                        "duration_sec": duration,
                        "model": self.provider.model,
                    },
                    created_at=now,
                    updated_at=now,
                )
            )
            db.execute(
                update(shots)
                .where(shots.c.id == shot["id"])
                .values(video_url=url, cost=func.coalesce(shots.c.cost, 0) + spent, updated_at=now)
            )

    def _render(self, task) -> VideoEpisodeResult:
        episode_id = task["episode_id"]
        with self.engine.connect() as db:
            episode = db.execute(
                select(episodes.c.project_id, episodes.c.episode_no, projects.c.aspect_ratio)
                .join(projects, projects.c.id == episodes.c.project_id)
                .where(episodes.c.id == episode_id)
            ).one()
            size = db.execute(
                select(func.count()).select_from(shots).where(shots.c.episode_id == episode_id)
            ).scalar_one()
            limit = min(MAX_UPGRADES, high_limit(size))
            candidates = (
                db.execute(
                    select(shots)
                    .where(
                        shots.c.episode_id == episode_id,
                        shots.c.importance == "high",
                        shots.c.render_mode == "ai_video",
                    )
                    .order_by(shots.c.shot_no)
                    .limit(limit + 1)
                )
                .mappings()
                .all()
            )
        warnings = []
        if not candidates:
            warnings.append("没有满足视频升级条件的镜头，整集使用静图")
        if len(candidates) > limit:
            warnings.append(f"超过本集 {limit} 镜的升级上限，余下镜头使用静图或已有短片")
        selected, total = [], 0.0
        for shot in candidates[:limit]:
            outcome, amount = self._upgrade(task, episode, shot)
            selected.append(outcome)
            total += amount
        return VideoEpisodeResult(shots=selected, cost_usd=round(total, 6), warnings=warnings)

    def run_once(self) -> bool:
        with worker_lock(self.engine, WORKER_LOCK) as acquired:
            if not acquired:
                return False
            with self.engine.begin() as db:
                db.execute(
                    update(video_tasks)
                    .where(video_tasks.c.status == "running")
                    .values(
                        status="failed", error_code="VIDEO_TASK_INTERRUPTED", updated_at=utcnow()
                    )
                )
                task_id = db.execute(
                    select(video_tasks.c.id)
                    .where(video_tasks.c.status == "queued")
                    .order_by(video_tasks.c.created_at, video_tasks.c.id)
                    .limit(1)
                ).scalar_one_or_none()
                if task_id is None:
                    return False
                task = (
                    db.execute(
                        update(video_tasks)
                        .where(video_tasks.c.id == task_id)
                        .values(status="running", updated_at=utcnow())
                        .returning(video_tasks)
                    )
                    .mappings()
                    .one_or_none()
                )
            if task is None:
                return True

            result = None
            error_code = None
            try:
                outcome = self._render(task)
                result = outcome.model_dump(mode="json")
                failures = sum(bool(shot.error_code) for shot in outcome.shots)
                status = "completed"
                if failures:
                    status = "partial_failed"
                    if failures == len(outcome.shots):
                        status, error_code = "failed", "VIDEO_GENERATION_FAILED"
            except Exception:
                logger.exception("Video task %s failed", task_id)
                status, error_code = "failed", "VIDEO_GENERATION_FAILED"
            with self.engine.begin() as db:
                db.execute(
                    update(video_tasks)
                    .where(video_tasks.c.id == task_id)
                    .values(
                        status=status, result=result, error_code=error_code, updated_at=utcnow()
                    )
                )
            return True
