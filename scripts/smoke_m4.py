"""Run M1 fixtures through mock voice/images and render a real MP4 into MinIO."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from smoke_m1 import DEFAULT_PREMISE, build_provider
from sqlalchemy import select

from app.config import load_settings
from app.database import create_engine_for
from app.models.script import OutlineRequest
from app.models.tables import assets
from app.providers.storage.base import parse_s3_url
from app.providers.storage.s3 import S3Storage
from app.services.script_service import create_outline, generate_episode_script
from app.services.storyboard_service import split_storyboard


def submit(client: httpx.Client, path: str, episode_id: str) -> str:
    response = client.post(path, json={"episode_id": episode_id})
    response.raise_for_status()
    assert response.status_code == 202
    return response.headers["location"]


def wait(client: httpx.Client, location: str) -> dict:
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        response = client.get(location)
        response.raise_for_status()
        task = response.json()
        if task["status"] == "completed":
            return task["result"]
        if task["status"] in {"failed", "partial_failed"}:
            raise RuntimeError(f"{location}: {task['status']} / {task.get('error_code')}")
        time.sleep(0.5)
    raise TimeoutError(location)


def main() -> int:
    if os.environ.get("RUN_M4_SMOKE") != "1":
        print("Set RUN_M4_SMOKE=1 to use Postgres and MinIO for this check.", file=sys.stderr)
        return 2
    settings = load_settings()
    if settings.image_provider != "mock" or settings.tts_provider != "mock":
        raise RuntimeError("The M4 smoke requires IMAGE_PROVIDER=mock and TTS_PROVIDER=mock.")
    engine = create_engine_for(settings)
    storage = S3Storage(
        endpoint=settings.minio_endpoint,
        bucket=settings.minio_bucket,
        access_key=settings.minio_root_user,
        secret_key=settings.minio_root_password.get_secret_value(),
    )
    try:
        provider = build_provider(engine, live=False, aspect_ratio="9:16", target_duration_sec=10)
        outline = create_outline(
            engine,
            provider,
            OutlineRequest(
                genre="动态漫验收",
                premise=DEFAULT_PREMISE,
                episode_count=3,
                aspect_ratio="9:16",
                target_duration_sec=10,
            ),
        )
        episode_id = outline.episode_ids[1]
        generate_episode_script(engine, provider, episode_id)
        split_storyboard(engine, provider, episode_id)
        api = os.environ.get("M4_API_URL", "http://127.0.0.1:8000")
        with httpx.Client(base_url=api, timeout=15, trust_env=False) as client:
            voice = submit(client, "/voice/synthesize", str(episode_id))
            image = submit(client, "/image/generate", str(episode_id))
            assert not wait(client, voice)["failed_shots"]
            assert not wait(client, image)["failed_shots"]
            result = wait(client, submit(client, "/render/episode", str(episode_id)))
            response = client.get(f"/episodes/{episode_id}/shots")
            response.raise_for_status()
            assert all(row["status"] == "rendered" for row in response.json()["shots"])

        bucket, video_key = parse_s3_url(result["video_url"])
        assert bucket == storage.bucket
        bucket, srt_key = parse_s3_url(result["subtitle_url"])
        assert bucket == storage.bucket
        with TemporaryDirectory(prefix="m4-smoke-") as workdir:
            path = Path(workdir) / "episode.mp4"
            path.write_bytes(storage.read(video_key))
            checked = subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_streams",
                    "-show_format",
                    "-of",
                    "json",
                    str(path),
                ],
                timeout=30,
            )
        info = json.loads(checked)
        video, sound = info["streams"]
        assert (video["width"], video["height"]) == (720, 1280)
        assert video["codec_name"] == "h264" and sound["codec_name"] == "aac"
        assert video["avg_frame_rate"] == "24/1"
        assert abs(float(info["format"]["duration"]) - result["duration_sec"]) <= 0.05
        subtitle = storage.read(srt_key).decode("utf-8")
        assert "-->" in subtitle and result["subtitle_count"] > 0
        with engine.connect() as connection:
            rows = (
                connection.execute(
                    select(assets.c.url).where(
                        assets.c.project_id == outline.project_id,
                        assets.c.kind.in_(("episode_video", "episode_subtitle")),
                    )
                )
                .scalars()
                .all()
            )
        assert set(rows) == {result["video_url"], result["subtitle_url"]}
        print(f"M4 smoke passed: {result['shot_count']} shots, {result['duration_sec']} s.")
    finally:
        storage.close()
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
