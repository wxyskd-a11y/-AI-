"""Dub one episode with local, fine-tuned GPT-SoVITS weights using the app's voice task store."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, update

from app.config import Settings
from app.database import create_engine_for, make_call_logger
from app.models.tables import episodes, utcnow, voice_tasks
from app.models.voice import VoiceSynthesizeResponse
from app.providers.storage.s3 import S3Storage
from app.providers.tts.gptsovits import GPTSoVitsTTSProvider, load_voice_profiles
from app.services import voice_service, voice_tasks as queue
from app.services.media_coordination import worker_lock


def dub(args: argparse.Namespace) -> None:
    profiles = load_voice_profiles(str(args.profiles.resolve(strict=True)))
    if not profiles or not all(
        p.gpt_weights
        and p.sovits_weights
        and Path(p.gpt_weights).is_file()
        and Path(p.sovits_weights).is_file()
        for p in profiles
    ):
        raise ValueError("每个参与配音的音色均须提供 GPT 与 SoVITS 微调权重")
    overrides = json.loads(args.cast.read_text(encoding="utf-8-sig"))
    if "narrator" not in {profile.voice_id for profile in profiles}:
        raise ValueError("请为画外音提供独立的 GPT-SoVITS 权重")
    settings = Settings(
        _env_file=args.env, db_host="127.0.0.1", minio_endpoint="http://127.0.0.1:9000"
    )
    engine = create_engine_for(settings)
    storage = S3Storage(
        endpoint=settings.minio_endpoint,
        bucket=settings.minio_bucket,
        access_key=settings.minio_root_user,
        secret_key=settings.minio_root_password.get_secret_value(),
    )
    provider = GPTSoVitsTTSProvider(
        base_url=args.server, profiles=profiles, timeout_sec=300
    )
    try:
        with worker_lock(engine, queue.WORKER_LOCK) as acquired:
            if not acquired:
                raise RuntimeError(
                    "其他配音作业正在运行，请在当前作业结束后调度 GPT-SoVITS"
                )
            with engine.connect() as db:
                project = db.execute(
                    select(episodes.c.project_id).where(episodes.c.id == args.episode)
                ).scalar_one()
            previous = queue.get(engine, args.resume_task) if args.resume_task else None
            if previous and (
                previous.episode_id != args.episode
                or not previous.result
                or not previous.result.failed_shots
                or previous.status not in ("partial_failed", "failed")
            ):
                raise ValueError("指定任务没有本剧集可补录的失败镜头")
            retry = frozenset(previous.result.failed_shots) if previous else None
            task = queue.submit(engine, args.episode)
            with engine.begin() as db:
                db.execute(
                    update(voice_tasks)
                    .where(voice_tasks.c.id == task.task_id)
                    .values(status="running", updated_at=utcnow())
                )
            print(f"GPT-SoVITS task {task.task_id}", flush=True)
            result, error = None, None
            try:
                voice_service.assign_voices(engine, provider, project, overrides)
                outcome = voice_service.synthesize_episode(
                    engine,
                    provider,
                    storage,
                    args.episode,
                    make_call_logger(engine),
                    shot_nos=set(retry) if retry is not None else None,
                )
                current = VoiceSynthesizeResponse.model_validate(
                    outcome, from_attributes=True
                )
                if previous:
                    remaining = [
                        shot
                        for shot in previous.result.shots
                        if shot.shot_no not in retry
                    ]
                    current.shots = sorted(
                        [*remaining, *current.shots], key=lambda shot: shot.shot_no
                    )
                    current.total_chars += previous.result.total_chars
                    current.cost_usd += previous.result.cost_usd
                result = current.model_dump(mode="json")
                if outcome.failed_shots:
                    raise RuntimeError(
                        f"GPT-SoVITS 失败镜头：{outcome.failed_shots}。{outcome.warnings}"
                    )
            except Exception as exc:
                error = exc
            finally:
                with engine.begin() as db:
                    db.execute(
                        update(voice_tasks)
                        .where(voice_tasks.c.id == task.task_id)
                        .values(
                            status="failed" if error else "completed",
                            result=result,
                            error_code="VOICE_SYNTHESIS_FAILED" if error else None,
                            updated_at=utcnow(),
                        )
                    )
            if error is not None:
                raise error
            args.output.write_text(
                json.dumps(
                    {
                        "task_id": str(task.task_id),
                        "status": "completed",
                        "result": result,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
    finally:
        provider.close()
        storage.close()
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--episode", type=UUID, required=True)
    parser.add_argument("--cast", type=Path, required=True)
    parser.add_argument("--profiles", type=Path, required=True)
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--server", default="http://127.0.0.1:9880")
    parser.add_argument("--resume-task", type=UUID, help="只补录该任务的失败镜头")
    dub(parser.parse_args())
