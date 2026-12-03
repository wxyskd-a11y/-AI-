"""The database backs the M2 queue; one worker owns it at a time."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from uuid import UUID, uuid4

from sqlalchemy import Engine, select, text, update

from app.models.tables import episodes, shots, utcnow, voice_tasks
from app.models.voice import VoiceSynthesizeResponse, VoiceTaskResponse
from app.providers.storage.base import ObjectStorage
from app.providers.tts.base import TTSProvider
from app.services.script_service import NotFound
from app.services.voice_service import CallLogger, synthesize_episode

logger = logging.getLogger(__name__)
WORKER_LOCK = 730002


def submit(engine: Engine, episode_id: UUID) -> VoiceTaskResponse:
    with engine.begin() as connection:
        # Serialize submissions for the same episode; repeated active requests share one task.
        episode = connection.execute(
            select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one_or_none()
        if episode is None:
            raise NotFound(f"剧集不存在：{episode_id}")
        has_shots = connection.execute(
            select(shots.c.id).where(shots.c.episode_id == episode_id).limit(1)
        ).scalar_one_or_none()
        if has_shots is None:
            raise ValueError("这一集还没有分镜，请先调用 /storyboard/split")
        active = (
            connection.execute(
                select(voice_tasks).where(
                    voice_tasks.c.episode_id == episode_id,
                    voice_tasks.c.status.in_(("queued", "running")),
                )
            )
            .mappings()
            .one_or_none()
        )
        if active is not None:
            return VoiceTaskResponse.model_validate(active)
        now = utcnow()
        row = (
            connection.execute(
                voice_tasks.insert()
                .values(
                    id=uuid4(),
                    episode_id=episode_id,
                    status="queued",
                    created_at=now,
                    updated_at=now,
                )
                .returning(voice_tasks)
            )
            .mappings()
            .one()
        )
        return VoiceTaskResponse.model_validate(row)


def get(engine: Engine, task_id: UUID) -> VoiceTaskResponse:
    with engine.connect() as connection:
        row = (
            connection.execute(select(voice_tasks).where(voice_tasks.c.id == task_id))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"配音任务不存在：{task_id}")
    return VoiceTaskResponse.model_validate(row)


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


class VoiceWorker:
    def __init__(
        self, engine: Engine, tts: TTSProvider, storage: ObjectStorage, call_logger: CallLogger
    ):
        self.engine = engine
        self.tts = tts
        self.storage = storage
        self.call_logger = call_logger

    def run_once(self) -> bool:
        with _worker_lock(self.engine) as acquired:
            if not acquired:
                return False
            with self.engine.begin() as connection:
                # A running row under an acquired lock can only belong to an interrupted worker.
                connection.execute(
                    update(voice_tasks)
                    .where(voice_tasks.c.status == "running")
                    .values(
                        status="failed", error_code="VOICE_TASK_INTERRUPTED", updated_at=utcnow()
                    )
                )
                task = connection.execute(
                    select(voice_tasks.c.id, voice_tasks.c.episode_id)
                    .where(voice_tasks.c.status == "queued")
                    .order_by(voice_tasks.c.created_at, voice_tasks.c.id)
                    .limit(1)
                ).one_or_none()
                if task is None:
                    return False
                connection.execute(
                    update(voice_tasks)
                    .where(voice_tasks.c.id == task.id)
                    .values(status="running", updated_at=utcnow())
                )

            result = None
            error_code = None
            try:
                outcome = synthesize_episode(
                    self.engine, self.tts, self.storage, task.episode_id, self.call_logger
                )
                result = VoiceSynthesizeResponse.model_validate(
                    outcome, from_attributes=True
                ).model_dump(mode="json")
                status = "completed"
                if outcome.failed_shots:
                    status = "partial_failed"
                    if len(outcome.failed_shots) == len(outcome.shots):
                        status, error_code = "failed", "VOICE_SYNTHESIS_FAILED"
            except Exception:
                logger.exception("Voice task %s failed", task.id)
                status, error_code = "failed", "VOICE_SYNTHESIS_FAILED"

            with self.engine.begin() as connection:
                connection.execute(
                    update(voice_tasks)
                    .where(voice_tasks.c.id == task.id)
                    .values(
                        status=status, result=result, error_code=error_code, updated_at=utcnow()
                    )
                )
            return True
