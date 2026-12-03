"""Database-backed M3 image task queue with a single Postgres-locked worker."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from uuid import UUID, uuid4

from sqlalchemy import Engine, select, text, update

from app.models.image import CharacterRefsResult, EpisodeImageResult, ImageTaskResponse
from app.models.tables import characters, episodes, image_tasks, projects, shots, utcnow
from app.providers.image.base import ImageProvider
from app.providers.storage.base import ObjectStorage
from app.services.image_service import (
    CallLogger,
    SleepFn,
    _default_backoff,
    generate_character_refs,
    generate_episode_images,
)
from app.services.script_service import NotFound

logger = logging.getLogger(__name__)
WORKER_LOCK = 730003


def submit_character_refs(
    engine: Engine,
    project_id: UUID,
    *,
    character_ids: list[UUID] | None = None,
    overwrite: bool = False,
) -> ImageTaskResponse:
    with engine.begin() as connection:
        project = connection.execute(
            select(projects.c.id).where(projects.c.id == project_id).with_for_update()
        ).scalar_one_or_none()
        if project is None:
            raise NotFound(f"项目不存在：{project_id}")
        cast_ids = set(
            connection.execute(
                select(characters.c.id).where(characters.c.project_id == project_id)
            ).scalars()
        )
        if not cast_ids:
            raise ValueError("项目还没有角色，请先调用 /script/outline")
        if character_ids is not None:
            if not character_ids:
                raise ValueError("character_ids 不能为空列表")
            missing = [str(cid) for cid in character_ids if cid not in cast_ids]
            if missing:
                raise ValueError("指定了不属于本项目的角色：" + "、".join(missing))

        active = (
            connection.execute(
                select(image_tasks).where(
                    image_tasks.c.project_id == project_id,
                    image_tasks.c.task_type == "character_refs",
                    image_tasks.c.status.in_(("queued", "running")),
                )
            )
            .mappings()
            .one_or_none()
        )
        if active is not None:
            return ImageTaskResponse.model_validate(active)

        now = utcnow()
        params = {
            "character_ids": [str(cid) for cid in character_ids] if character_ids else None,
            "overwrite": overwrite,
        }
        row = (
            connection.execute(
                image_tasks.insert()
                .values(
                    id=uuid4(),
                    task_type="character_refs",
                    project_id=project_id,
                    episode_id=None,
                    params=params,
                    status="queued",
                    created_at=now,
                    updated_at=now,
                )
                .returning(image_tasks)
            )
            .mappings()
            .one()
        )
        return ImageTaskResponse.model_validate(row)


def submit_episode_images(
    engine: Engine,
    episode_id: UUID,
    *,
    shot_nos: list[int] | None = None,
    overwrite: bool = True,
) -> ImageTaskResponse:
    with engine.begin() as connection:
        episode = (
            connection.execute(
                select(episodes.c.id, episodes.c.project_id)
                .where(episodes.c.id == episode_id)
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if episode is None:
            raise NotFound(f"剧集不存在：{episode_id}")
        known_shots = set(
            connection.execute(
                select(shots.c.shot_no).where(shots.c.episode_id == episode_id)
            ).scalars()
        )
        if not known_shots:
            raise ValueError("这一集还没有分镜，请先调用 /storyboard/split")
        if shot_nos is not None:
            if not shot_nos:
                raise ValueError("shot_nos 不能为空列表")
            missing = sorted(set(shot_nos) - known_shots)
            if missing:
                raise ValueError("指定了不存在的镜号：" + "、".join(str(n) for n in missing))

        active = (
            connection.execute(
                select(image_tasks).where(
                    image_tasks.c.episode_id == episode_id,
                    image_tasks.c.task_type == "episode_shots",
                    image_tasks.c.status.in_(("queued", "running")),
                )
            )
            .mappings()
            .one_or_none()
        )
        if active is not None:
            return ImageTaskResponse.model_validate(active)

        now = utcnow()
        params = {
            "shot_nos": sorted(set(shot_nos)) if shot_nos else None,
            "overwrite": overwrite,
        }
        row = (
            connection.execute(
                image_tasks.insert()
                .values(
                    id=uuid4(),
                    task_type="episode_shots",
                    project_id=episode["project_id"],
                    episode_id=episode_id,
                    params=params,
                    status="queued",
                    created_at=now,
                    updated_at=now,
                )
                .returning(image_tasks)
            )
            .mappings()
            .one()
        )
        return ImageTaskResponse.model_validate(row)


def get(engine: Engine, task_id: UUID) -> ImageTaskResponse:
    with engine.connect() as connection:
        row = (
            connection.execute(select(image_tasks).where(image_tasks.c.id == task_id))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"生图任务不存在：{task_id}")
    return ImageTaskResponse.model_validate(row)


@contextmanager
def _worker_lock(engine: Engine):
    if engine.dialect.name != "postgresql":  # SQLite unit tests run one worker explicitly.
        yield True
        return
    with engine.connect() as connection:
        acquired = connection.execute(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK}
        ).scalar_one()
        try:
            connection.commit()
            yield acquired
        finally:
            if acquired:
                try:
                    connection.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": WORKER_LOCK}
                    )
                    connection.commit()
                except Exception:
                    connection.invalidate()
                    raise


class ImageWorker:
    def __init__(
        self,
        engine: Engine,
        image_provider: ImageProvider,
        storage: ObjectStorage,
        call_logger: CallLogger,
        *,
        sleep_fn: SleepFn = _default_backoff,
    ) -> None:
        self.engine = engine
        self.image_provider = image_provider
        self.storage = storage
        self.call_logger = call_logger
        self.sleep_fn = sleep_fn

    def run_once(self) -> bool:
        with _worker_lock(self.engine) as acquired:
            if not acquired:
                return False
            with self.engine.begin() as connection:
                # Any running row while holding the sole lock came from a crashed worker.
                connection.execute(
                    update(image_tasks)
                    .where(image_tasks.c.status == "running")
                    .values(
                        status="failed",
                        error_code="IMAGE_TASK_INTERRUPTED",
                        updated_at=utcnow(),
                    )
                )
                task = (
                    connection.execute(
                        select(image_tasks)
                        .where(image_tasks.c.status == "queued")
                        .order_by(image_tasks.c.created_at, image_tasks.c.id)
                        .limit(1)
                    )
                    .mappings()
                    .one_or_none()
                )
                if task is None:
                    return False
                connection.execute(
                    update(image_tasks)
                    .where(image_tasks.c.id == task["id"])
                    .values(status="running", updated_at=utcnow())
                )

            result = None
            error_code = None
            params = task["params"] or {}
            try:
                if task["task_type"] == "character_refs":
                    raw_ids = params.get("character_ids")
                    char_ids = [UUID(cid) for cid in raw_ids] if raw_ids else None
                    outcome = generate_character_refs(
                        self.engine,
                        self.image_provider,
                        self.storage,
                        task["project_id"],
                        self.call_logger,
                        character_ids=char_ids,
                        overwrite=bool(params.get("overwrite", False)),
                        sleep_fn=self.sleep_fn,
                    )
                    result = CharacterRefsResult.model_validate(
                        outcome, from_attributes=True
                    ).model_dump(mode="json")
                    status = "completed"
                    if outcome.failed_characters:
                        status = "partial_failed"
                        if len(outcome.failed_characters) == len(outcome.characters):
                            status, error_code = "failed", "IMAGE_GENERATION_FAILED"
                else:
                    outcome = generate_episode_images(
                        self.engine,
                        self.image_provider,
                        self.storage,
                        task["episode_id"],
                        self.call_logger,
                        shot_nos=params.get("shot_nos"),
                        overwrite=bool(params.get("overwrite", True)),
                        sleep_fn=self.sleep_fn,
                    )
                    result = EpisodeImageResult.model_validate(
                        outcome, from_attributes=True
                    ).model_dump(mode="json")
                    status = "completed"
                    if outcome.failed_shots:
                        status = "partial_failed"
                        if len(outcome.failed_shots) == len(outcome.shots):
                            status, error_code = "failed", "IMAGE_GENERATION_FAILED"
            except Exception:
                logger.exception("Image task %s failed", task["id"])
                status, error_code = "failed", "IMAGE_GENERATION_FAILED"

            with self.engine.begin() as connection:
                connection.execute(
                    update(image_tasks)
                    .where(image_tasks.c.id == task["id"])
                    .values(
                        status=status,
                        result=result,
                        error_code=error_code,
                        updated_at=utcnow(),
                    )
                )
            return True


__all__ = [
    "WORKER_LOCK",
    "ImageWorker",
    "get",
    "submit_character_refs",
    "submit_episode_images",
]
