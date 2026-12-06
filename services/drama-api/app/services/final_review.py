"""Final review queue, scoped to individual immutable render jobs."""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol
from uuid import UUID, uuid5

from sqlalchemy import Connection, Engine, select, update

from app.models.final_review import CapCutHandoff, FinalReport, FinalReviewJob, HumanDecision
from app.models.render import EditAsset, RenderResult
from app.models.tables import assets, episodes, projects, render_tasks, utcnow
from app.models.tables import final_review_jobs as jobs
from app.providers.final_review import MAX_VIDEO_BYTES, ReviewProviderError
from app.providers.storage.base import ObjectStorage, StorageError, parse_s3_url
from app.services.media_coordination import worker_lock
from app.services.script_service import NotFound

logger = logging.getLogger(__name__)
WORKER_LOCK = 730017
MAX_EDIT_EXPORT_BYTES = 256 * 1024 * 1024


class Reviewer(Protocol):
    def review(self, video: bytes, srt: str, duration: float, episode_id: UUID) -> FinalReport: ...


class ReviewConflict(ValueError):
    pass


def enqueue(connection: Connection, render_id: UUID, episode_id: UUID, *, editing=False) -> None:
    stamp = utcnow()
    connection.execute(
        jobs.insert().values(
            render_task_id=render_id,
            episode_id=episode_id,
            status="awaiting_edit" if editing else "queued",
            created_at=stamp,
            updated_at=stamp,
        )
    )


def current_render(connection: Connection, episode_id: UUID) -> UUID | None:
    return connection.execute(
        select(render_tasks.c.id)
        .where(
            render_tasks.c.episode_id == episode_id,
            render_tasks.c.status.in_(("queued", "running", "completed")),
        )
        .order_by(render_tasks.c.created_at.desc(), render_tasks.c.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def submit(engine: Engine, render_id: UUID) -> FinalReviewJob:
    """Queue a previously completed cut or retry a failed review."""
    with engine.begin() as conn:
        render = (
            conn.execute(select(render_tasks).where(render_tasks.c.id == render_id))
            .mappings()
            .one_or_none()
        )
        if not render:
            raise NotFound("没有找到渲染任务")
        episode_id = render["episode_id"]
        conn.execute(
            select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one()
        if render["status"] != "completed" or current_render(conn, episode_id) != render_id:
            raise ReviewConflict("请审核当前已完成的成片版本")
        existing = conn.execute(
            select(jobs.c.status).where(jobs.c.render_task_id == render_id)
        ).scalar_one_or_none()
        if not existing:
            enqueue(conn, render_id, episode_id)
        elif existing in {"failed", "awaiting_edit"}:
            conn.execute(
                update(jobs)
                .where(jobs.c.render_task_id == render_id, jobs.c.status == existing)
                .values(status="queued", error_code=None, updated_at=utcnow())
            )
    return get(engine, render_id)


def get(engine: Engine, render_id: UUID) -> FinalReviewJob:
    with engine.connect() as conn:
        row = (
            conn.execute(job_details().where(jobs.c.render_task_id == render_id))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound("没有找到这版成片的审查")
    return FinalReviewJob.model_validate(row)


def job_details():
    return (
        select(
            jobs,
            projects.c.title.label("project_title"),
            episodes.c.episode_no,
            render_tasks.c.result["source_render_task_id"]
            .as_string()
            .label("source_render_task_id"),
        )
        .select_from(jobs)
        .join(episodes, episodes.c.id == jobs.c.episode_id)
        .join(projects, projects.c.id == episodes.c.project_id)
        .join(render_tasks, render_tasks.c.id == jobs.c.render_task_id)
    )


def list_jobs(engine: Engine) -> list[FinalReviewJob]:
    with engine.connect() as conn:
        rows = (
            conn.execute(job_details().order_by(jobs.c.created_at.desc()).limit(30))
            .mappings()
            .all()
        )
    return [FinalReviewJob.model_validate(row) for row in rows]


def pending_capcut(engine: Engine) -> list[CapCutHandoff]:
    newer = render_tasks.alias()
    latest = (
        select(newer.c.id)
        .where(
            newer.c.episode_id == jobs.c.episode_id,
            newer.c.status.in_(("queued", "running", "completed")),
        )
        .order_by(newer.c.created_at.desc(), newer.c.id.desc())
        .limit(1)
        .correlate(jobs)
        .scalar_subquery()
    )
    with engine.connect() as conn:
        rows = (
            conn.execute(
                job_details()
                .add_columns(render_tasks.c.result.label("render_result"))
                .where(
                    jobs.c.status == "awaiting_edit",
                    jobs.c.capcut_imported_at.is_(None),
                    jobs.c.render_task_id == latest,
                )
                .order_by(jobs.c.updated_at, jobs.c.render_task_id)
                .limit(20)
            )
            .mappings()
            .all()
        )
    handoffs = []
    for row in rows:
        result = {**row, **row["render_result"]}
        result["edit_assets"] = [
            {**item, "index": index} for index, item in enumerate(result.get("edit_assets", []))
        ]
        handoffs.append(CapCutHandoff.model_validate(result))
    return handoffs


def mark_capcut_imported(engine: Engine, render_id: UUID) -> FinalReviewJob:
    with engine.begin() as conn:
        row = (
            conn.execute(select(jobs).where(jobs.c.render_task_id == render_id))
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise NotFound("没有找到这版成片的审查")
        conn.execute(
            select(episodes.c.id).where(episodes.c.id == row["episode_id"]).with_for_update()
        ).scalar_one()
        if row["capcut_imported_at"] is None:
            if (
                row["status"] != "awaiting_edit"
                or current_render(conn, row["episode_id"]) != render_id
            ):
                raise ReviewConflict("当前版本已退出 CapCut 精剪队列")
            conn.execute(
                update(jobs)
                .where(jobs.c.render_task_id == render_id)
                .values(capcut_imported_at=utcnow())
            )
    return get(engine, render_id)


def edit_asset(engine: Engine, storage: ObjectStorage, render_id: UUID, index: int):
    with engine.connect() as conn:
        result = conn.execute(
            select(render_tasks.c.result)
            .join(jobs, jobs.c.render_task_id == render_tasks.c.id)
            .where(render_tasks.c.id == render_id, jobs.c.status == "awaiting_edit")
        ).scalar_one_or_none()
    if not result or not 0 <= index < len(result.get("edit_assets", [])):
        raise NotFound("没有找到这项剪辑素材")
    item = EditAsset.model_validate(result["edit_assets"][index])
    return item, read_asset(storage, item.url)


def probe_export(path: Path) -> tuple[int, int, float, float]:
    try:
        data = json.loads(
            subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file",
                    "-f",
                    "mov",
                    "-select_streams",
                    "V:0",
                    "-show_entries",
                    "stream=width,height,avg_frame_rate:format=duration",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                check=True,
                timeout=15,
            ).stdout
        )
        stream = data["streams"][0]
        width, height = int(stream["width"]), int(stream["height"])
        fps = float(Fraction(stream["avg_frame_rate"]))
        duration = float(data["format"]["duration"])
        if not (
            0 < width <= 4096 and 0 < height <= 4096 and 0 < fps <= 120 and 0 < duration <= 900
        ):
            raise ValueError
        return width, height, fps, duration
    except (
        subprocess.SubprocessError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        ZeroDivisionError,
    ) as exc:
        raise ReviewConflict("请提交可播放的 MP4，时长不得超过 15 分钟") from exc


def submit_edited(
    engine: Engine, storage: ObjectStorage, render_id: UUID, path: Path
) -> FinalReviewJob:
    video = path.read_bytes()
    version_id = uuid5(render_id, hashlib.sha256(video).hexdigest())
    width, height, fps, duration = probe_export(path)
    with engine.begin() as conn:
        row = (
            conn.execute(
                job_details()
                .add_columns(render_tasks.c.result, projects.c.id.label("project_id"))
                .where(jobs.c.render_task_id == render_id)
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise NotFound("没有找到待精剪的成片")
        episode_id = row["episode_id"]
        conn.execute(
            select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one()
        current = current_render(conn, episode_id)
        if current == version_id:
            pass
        else:
            status = conn.execute(
                select(jobs.c.status).where(jobs.c.render_task_id == render_id)
            ).scalar_one()
            is_edit = status == "awaiting_edit" or (
                status == "changes_requested" and row["source_render_task_id"]
            )
            if current != render_id or not is_edit:
                raise ReviewConflict("请打开当前等待精剪或退回修改的版本")
            old = RenderResult.model_validate(row["result"])
            if abs(width * old.height - height * old.width) > max(old.width, old.height) * 2:
                raise ReviewConflict(f"导出画幅需与粗剪一致（{old.width}×{old.height}）")
            prefix = (
                f"projects/{row['project_id']}/episodes/{row['episode_no']:03d}"
                f"/renders/{version_id}"
            )
            video_url = storage.put(f"{prefix}/episode.mp4", video, "video/mp4")
            subtitle_url = storage.put(f"{prefix}/episode.srt", b"", "text/plain")
            result = old.model_copy(
                update={
                    "video_url": video_url,
                    "subtitle_url": subtitle_url,
                    "width": width,
                    "height": height,
                    "fps": fps,
                    "duration_sec": round(duration, 3),
                    "subtitle_count": 0,
                    "edit_assets": [],
                    "source_render_task_id": UUID(row["source_render_task_id"])
                    if row["source_render_task_id"]
                    else render_id,
                    "review_path": f"/final-review?render_task_id={version_id}",
                }
            )
            now = utcnow()
            conn.execute(
                render_tasks.insert().values(
                    id=version_id,
                    episode_id=episode_id,
                    status="completed",
                    edit_mode="capcut",
                    result=result.model_dump(mode="json"),
                    created_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                assets.insert().values(
                    id=version_id,
                    project_id=row["project_id"],
                    kind="episode_video",
                    url=video_url,
                    meta_json={
                        "episode_id": str(episode_id),
                        "task_id": str(version_id),
                        "duration_sec": duration,
                    },
                    created_at=now,
                    updated_at=now,
                )
            )
            enqueue(conn, version_id, episode_id)
            conn.execute(
                update(jobs)
                .where(jobs.c.render_task_id == render_id)
                .values(
                    status="edited" if status == "awaiting_edit" else status,
                    edited_render_id=version_id,
                    updated_at=now,
                )
            )
    return get(engine, version_id)


def decide(engine: Engine, render_id: UUID, decision: HumanDecision) -> FinalReviewJob:
    with engine.begin() as conn:
        episode_id = conn.execute(
            select(jobs.c.episode_id).where(jobs.c.render_task_id == render_id)
        ).scalar_one_or_none()
        if episode_id is None:
            raise NotFound("没有找到这版成片的审查")
        conn.execute(
            select(episodes.c.id).where(episodes.c.id == episode_id).with_for_update()
        ).scalar_one()
        if current_render(conn, episode_id) != render_id:
            raise ReviewConflict("已有新版成片，请审核新版")
        result = conn.execute(
            update(jobs)
            .where(jobs.c.render_task_id == render_id, jobs.c.status == "awaiting_human")
            .values(
                status=decision.status, reviewer_note=decision.note or None, updated_at=utcnow()
            )
        )
        if result.rowcount != 1:
            raise ReviewConflict("只有完成 AI 审查并等待人工处理的成片可以签审")
    return get(engine, render_id)


def media(engine: Engine, storage: ObjectStorage, render_id: UUID, field: str) -> bytes:
    with engine.connect() as conn:
        result = conn.execute(
            select(render_tasks.c.result)
            .join(jobs, jobs.c.render_task_id == render_tasks.c.id)
            .where(render_tasks.c.id == render_id, render_tasks.c.status == "completed")
        ).scalar_one_or_none()
    if not result:
        raise NotFound("没有找到这版成片的文件")
    return read_asset(storage, result.get(field))


def read_asset(storage: ObjectStorage, url: str | None) -> bytes:
    if not url:
        raise StorageError("缺少审核素材")
    _, key = parse_s3_url(url)
    if storage.url_for(key) != url:
        raise StorageError("审查文件不在本项目的对象存储桶")
    return storage.read(key)


def review_proxy(video: bytes, duration: float) -> bytes:
    if len(video) <= MAX_VIDEO_BYTES:
        return video
    with TemporaryDirectory(prefix="final-review-") as tmp:
        source = Path(tmp) / "source.mp4"
        target = Path(tmp) / "review.mp4"
        source.write_bytes(video)
        bitrate = min(550_000, max(24_000, int(8_000_000 * 8 / duration) - 32_000))
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-vf",
                "scale='min(640,iw)':-2,fps=8",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-b:v",
                str(bitrate),
                "-maxrate",
                str(bitrate),
                "-bufsize",
                str(bitrate * 2),
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "32k",
                "-ac",
                "1",
                str(target),
            ],
            check=True,
            timeout=180,
            capture_output=True,
        )
        if not 0 < target.stat().st_size <= MAX_VIDEO_BYTES:
            raise ReviewProviderError("REVIEW_VIDEO_SIZE")
        return target.read_bytes()


class FinalReviewWorker:
    def __init__(self, engine: Engine, storage: ObjectStorage, reviewer: Reviewer):
        self.engine, self.storage, self.reviewer = engine, storage, reviewer

    def run_once(self) -> bool:
        with worker_lock(self.engine, WORKER_LOCK) as acquired:
            if not acquired:
                return False
            with self.engine.begin() as conn:
                conn.execute(
                    update(jobs)
                    .where(jobs.c.status == "running")
                    .values(status="failed", error_code="REVIEW_INTERRUPTED", updated_at=utcnow())
                )
                job = conn.execute(
                    select(jobs.c.render_task_id, jobs.c.episode_id, render_tasks.c.result)
                    .join(render_tasks, render_tasks.c.id == jobs.c.render_task_id)
                    .where(jobs.c.status == "queued")
                    .order_by(jobs.c.created_at, jobs.c.render_task_id)
                    .limit(1)
                ).one_or_none()
                if job is None:
                    return False
                conn.execute(
                    update(jobs)
                    .where(jobs.c.render_task_id == job.render_task_id)
                    .values(status="running", updated_at=utcnow())
                )
            report, error_code = None, None
            try:
                result = job.result
                duration = float(result["duration_sec"])
                video = review_proxy(read_asset(self.storage, result["video_url"]), duration)
                srt = read_asset(self.storage, result["subtitle_url"]).decode(
                    "utf-8-sig", "replace"
                )
                report = self.reviewer.review(video, srt, duration, job.episode_id).model_dump(
                    mode="json"
                )
            except ReviewProviderError as exc:
                error_code = exc.code
            except Exception:
                logger.exception("Final review failed for %s", job.render_task_id)
                error_code = "REVIEW_MEDIA_OR_PROCESSING_ERROR"
            with self.engine.begin() as conn:
                conn.execute(
                    update(jobs)
                    .where(jobs.c.render_task_id == job.render_task_id)
                    .values(
                        status="failed" if error_code else "awaiting_human",
                        report=report,
                        error_code=error_code,
                        updated_at=utcnow(),
                    )
                )
            return True
