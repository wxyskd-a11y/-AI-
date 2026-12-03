"""Guard episode media writes and share PostgreSQL worker lock handling."""

from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import Connection, Engine, select, text

from app.models.tables import render_tasks, video_tasks

ACTIVE = ("queued", "running")


class EpisodeBusy(RuntimeError):
    pass


def require_no_render(connection: Connection, episode_id: UUID) -> None:
    # The caller must hold the episode row lock.
    active = connection.execute(
        select(render_tasks.c.id).where(
            render_tasks.c.episode_id == episode_id, render_tasks.c.status.in_(ACTIVE)
        )
    ).scalar_one_or_none()
    if active is not None:
        raise EpisodeBusy("该集正在渲染，请等待任务完成再修改分镜、配音或图片")


def require_no_video(connection: Connection, episode_id: UUID) -> None:
    active = connection.execute(
        select(video_tasks.c.id).where(
            video_tasks.c.episode_id == episode_id, video_tasks.c.status.in_(ACTIVE)
        )
    ).scalar_one_or_none()
    if active is not None:
        raise EpisodeBusy("该集正在升级视频，请等待任务完成后再修改分镜或媒体")


@contextmanager
def worker_lock(engine: Engine, key: int):
    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect() as connection:
        acquired = connection.execute(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
        ).scalar_one()
        try:
            connection.commit()
            yield acquired
        finally:
            if acquired:
                try:
                    connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                    connection.commit()
                except Exception:
                    connection.invalidate()
                    raise
