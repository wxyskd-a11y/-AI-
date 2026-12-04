"""Verify the real Postgres queue and MinIO WAV with mock TTS."""

from __future__ import annotations

import io
import os
import sys
import time
import wave
from urllib.parse import urlsplit

import httpx
from smoke_m1 import DEFAULT_PREMISE, build_provider
from sqlalchemy import select

from app.config import load_settings
from app.database import create_engine_for
from app.models.script import OutlineRequest
from app.models.tables import assets, llm_calls
from app.providers.storage.s3 import S3Storage
from app.services.script_service import create_outline, generate_episode_script
from app.services.storyboard_service import split_storyboard


def wait_for_task(client: httpx.Client, task_id: str) -> dict:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        response = client.get(f"/voice/tasks/{task_id}")
        response.raise_for_status()
        task = response.json()
        if task["status"] == "completed":
            return task["result"]
        if task["status"] in {"failed", "partial_failed"}:
            raise RuntimeError(f"Voice task {task_id} ended with status {task['status']}")
        time.sleep(0.5)
    raise TimeoutError(f"Timed out waiting for voice task {task_id}")


def main() -> int:
    if os.environ.get("RUN_M2_SMOKE") != "1":
        print("Set RUN_M2_SMOKE=1 to enable the live Postgres/MinIO check.", file=sys.stderr)
        return 2
    live = os.environ.get("RUN_LIVE") == "1"
    settings = load_settings()
    if not live and settings.tts_provider != "mock":
        raise RuntimeError("M2 smoke requires TTS_PROVIDER=mock (or set RUN_LIVE=1).")
    engine = create_engine_for(settings)
    storage = S3Storage(
        endpoint=settings.minio_endpoint,
        bucket=settings.minio_bucket,
        access_key=settings.minio_root_user,
        secret_key=settings.minio_root_password.get_secret_value(),
    )
    try:
        provider = build_provider(engine, live=False, aspect_ratio="16:9", target_duration_sec=72)
        outline = create_outline(
            engine,
            provider,
            OutlineRequest(
                genre="重生逆袭", premise=DEFAULT_PREMISE, episode_count=3, target_duration_sec=72
            ),
        )
        episode_id = outline.episode_ids[1]
        generate_episode_script(engine, provider, episode_id)
        split_storyboard(engine, provider, episode_id)

        api = os.environ.get("M2_API_URL", "http://127.0.0.1:8000")
        with httpx.Client(base_url=api, timeout=10, trust_env=False) as client:
            response = client.post("/voice/synthesize", json={"episode_id": str(episode_id)})
            response.raise_for_status()
            assert response.status_code == 202
            accepted = response.json()
            assert accepted["status"] == "queued"
            result = wait_for_task(client, accepted["task_id"])
            public_shots = client.get(f"/episodes/{episode_id}/shots")
            public_shots.raise_for_status()

        voiced = {
            item["shot_no"]: item["audio_url"] for item in result["shots"] if item["audio_url"]
        }
        assert voiced and not result["failed_shots"]
        assert voiced == {
            item["shot_no"]: item["audio_url"]
            for item in public_shots.json()["shots"]
            if item["audio_url"]
        }
        with engine.connect() as connection:
            rows = connection.execute(
                select(assets.c.url, assets.c.meta_json).where(
                    assets.c.project_id == outline.project_id, assets.c.kind == "shot_audio"
                )
            ).all()
            calls = connection.execute(
                select(llm_calls.c.id).where(
                    llm_calls.c.episode_id == episode_id,
                    llm_calls.c.purpose == "tts",
                    llm_calls.c.ok.is_(True),
                )
            ).all()
        assert len(rows) == len(voiced)
        assert len(calls) == sum(len(row.meta_json["segments"]) for row in rows)
        for row in rows:
            location = urlsplit(row.url)
            assert location.scheme == "s3" and location.netloc == settings.minio_bucket
            with wave.open(io.BytesIO(storage.read(location.path[1:])), "rb") as audio:
                assert audio.getsampwidth() == 2 and audio.getnframes() > 0
                duration = audio.getnframes() / audio.getframerate()
            assert voiced[row.meta_json["shot_no"]] == row.url
            assert abs(duration - row.meta_json["audio_duration_sec"]) < 0.001
        print(f"M2 smoke passed: {len(voiced)} WAV objects read back from MinIO.")
    finally:
        storage.close()
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
