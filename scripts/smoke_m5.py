"""Verify mixed still/video output through the real API and object store or offline."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from smoke_m1 import DEFAULT_PREMISE, build_provider
from smoke_m4 import submit, wait
from sqlalchemy import create_engine, select

from app.config import load_settings
from app.database import create_engine_for, make_call_logger
from app.models.script import OutlineRequest
from app.models.tables import llm_calls, metadata
from app.providers.image import build_image_provider
from app.providers.storage.base import parse_s3_url
from app.providers.storage.memory import MemoryStorage
from app.providers.storage.s3 import S3Storage
from app.providers.tts.mock import MockTTSProvider
from app.providers.video import build_video_provider
from app.services import image_tasks, render_tasks, video_tasks, voice_tasks
from app.services.script_service import create_outline, generate_episode_script
from app.services.storyboard_service import split_storyboard


def offline(engine, storage, episode_id):
    log = make_call_logger(engine)
    voice_tasks.submit(engine, episode_id)
    image_tasks.submit_episode_images(engine, episode_id)
    assert voice_tasks.VoiceWorker(engine, MockTTSProvider(), storage, log).run_once()
    assert image_tasks.ImageWorker(engine, build_image_provider("mock"), storage, log).run_once()

    accepted = video_tasks.submit(engine, episode_id)
    assert video_tasks.VideoWorker(engine, storage, build_video_provider("mock"), log).run_once()
    video = video_tasks.get(engine, accepted.task_id)
    assert video.status == "completed", video
    accepted = render_tasks.submit(engine, episode_id)
    assert render_tasks.RenderWorker(engine, storage).run_once()
    render = render_tasks.get(engine, accepted.task_id)
    assert render.status == "completed", render
    return video.result.model_dump(), render.result.model_dump()


def via_api(episode_id):
    api = os.environ.get("M5_API_URL", "http://127.0.0.1:8000")
    with httpx.Client(base_url=api, timeout=20, trust_env=False) as client:
        voice = submit(client, "/voice/synthesize", str(episode_id))
        image = submit(client, "/image/generate", str(episode_id))
        assert not wait(client, voice)["failed_shots"]
        assert not wait(client, image)["failed_shots"]
        video = wait(client, submit(client, "/video/generate", str(episode_id)))
        render = wait(client, submit(client, "/render/episode", str(episode_id)))
        return video, render


def read_result(storage, url: str) -> bytes:
    bucket, key = parse_s3_url(url)
    assert storage.url_for(key) == url, bucket
    return storage.read(key)


def check_result(engine, storage, episode_id, video, render, output: Path | None) -> None:
    assert len(video["shots"]) == 1 and video["cost_usd"] == 0
    shot = video["shots"][0]
    assert shot["status"] == "generated"
    assert render["shot_count"] == 5 and render["video_shot_count"] == 1
    clip = read_result(storage, shot["video_url"])
    assert 0 < video_tasks.inspect_clip(clip) <= 8.1
    movie = read_result(storage, render["video_url"])
    captions = read_result(storage, render["subtitle_url"])
    with TemporaryDirectory(prefix="m5-smoke-") as directory:
        mp4 = Path(directory) / "episode.mp4"
        mp4.write_bytes(movie)
        probe = json.loads(
            subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_streams",
                    "-show_format",
                    "-of",
                    "json",
                    str(mp4),
                ],
                timeout=30,
            )
        )
    picture, sound = probe["streams"]
    assert (picture["width"], picture["height"], picture["avg_frame_rate"]) == (720, 1280, "24/1")
    assert picture["codec_name"] == "h264" and sound["codec_name"] == "aac"
    assert abs(float(probe["format"]["duration"]) - render["duration_sec"]) <= 0.05
    assert b"-->" in captions
    with engine.connect() as db:
        calls = db.execute(
            select(llm_calls.c.ok, llm_calls.c.cost_estimate).where(
                llm_calls.c.episode_id == episode_id, llm_calls.c.purpose == "shot_video"
            )
        ).all()
    assert calls == [(True, 0)]
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
        for name, data in (
            ("key-shot.mp4", clip),
            ("episode.mp4", movie),
            ("episode.srt", captions),
        ):
            (output / name).write_bytes(data)
    print(f"M5 smoke passed: 1 video shot, 5 total shots, {render['duration_sec']} s.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.offline:
        engine = create_engine("sqlite:///:memory:")
        metadata.create_all(engine)
        storage = MemoryStorage()
    else:
        if os.environ.get("RUN_M5_SMOKE") != "1":
            print("Set RUN_M5_SMOKE=1 to check Postgres/MinIO or use --offline.", file=sys.stderr)
            return 2
        settings = load_settings()
        if {settings.image_provider, settings.tts_provider, settings.video_provider} != {"mock"}:
            raise RuntimeError("M5 smoke requires mock image, voice and video adapters.")
        engine = create_engine_for(settings)
        storage = S3Storage(
            endpoint=settings.minio_endpoint,
            bucket=settings.minio_bucket,
            access_key=settings.minio_root_user,
            secret_key=settings.minio_root_password.get_secret_value(),
        )
    try:
        provider = build_provider(engine, live=False, aspect_ratio="9:16", target_duration_sec=25)
        outline = create_outline(
            engine,
            provider,
            OutlineRequest(
                genre="动态漫验收",
                premise=DEFAULT_PREMISE,
                episode_count=3,
                aspect_ratio="9:16",
                target_duration_sec=25,
            ),
        )
        episode = outline.episode_ids[1]
        generate_episode_script(engine, provider, episode)
        split_storyboard(engine, provider, episode)
        video, render = offline(engine, storage, episode) if args.offline else via_api(episode)
        check_result(engine, storage, episode, video, render, args.output)
    finally:
        storage.close()
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
