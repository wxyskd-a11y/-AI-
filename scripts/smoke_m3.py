"""Verify the M3 Postgres image queue, ref upload, and MinIO PNG read-back."""

from __future__ import annotations

import base64
import os
import sys
import time
from urllib.parse import urlsplit

import httpx
from smoke_m1 import DEFAULT_PREMISE, build_provider
from sqlalchemy import select

from app.config import load_settings
from app.database import create_engine_for
from app.models.script import OutlineRequest
from app.models.tables import assets, llm_calls
from app.providers.image.png import make_png, parse_image_info
from app.providers.storage.s3 import S3Storage
from app.services.script_service import create_outline, generate_episode_script, get_characters
from app.services.storyboard_service import split_storyboard

FAN_STYLE_NOTES = "二次元科幻废土动画赛璐璐厚涂质感，冷调工业光影，电影宽银幕构图"


def wait_for_image_task(client: httpx.Client, task_id: str) -> dict:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        response = client.get(f"/image/tasks/{task_id}")
        response.raise_for_status()
        task = response.json()
        if task["status"] == "completed":
            return task["result"]
        if task["status"] in {"failed", "partial_failed"}:
            raise RuntimeError(
                f"Image task {task_id} ended with status {task['status']} "
                f"(error_code={task.get('error_code')})"
            )
        time.sleep(0.5)
    raise TimeoutError(f"Timed out waiting for image task {task_id}")


def main() -> int:
    if os.environ.get("RUN_M3_SMOKE") != "1":
        print("Set RUN_M3_SMOKE=1 to enable the live Postgres/MinIO M3 check.", file=sys.stderr)
        return 2

    live = os.environ.get("RUN_LIVE") == "1"
    settings = load_settings()
    if not live and settings.image_provider != "mock":
        raise RuntimeError("Offline M3 smoke requires IMAGE_PROVIDER=mock (or set RUN_LIVE=1).")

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
                genre="科幻二创",
                premise=DEFAULT_PREMISE,
                episode_count=3,
                style_notes=FAN_STYLE_NOTES,
                aspect_ratio="16:9",
                target_duration_sec=72,
                content_mode="fan",
            ),
        )
        episode_id = outline.episode_ids[1]
        generate_episode_script(engine, provider, episode_id)
        split_storyboard(engine, provider, episode_id)

        cast = get_characters(engine, outline.project_id)
        assert len(cast) >= 2
        uploaded_char = cast[0]
        uploaded_png = make_png(240, 320, f"fan-ref-{uploaded_char['name']}")

        api = os.environ.get("M3_API_URL", "http://127.0.0.1:8000")
        with httpx.Client(base_url=api, timeout=15, trust_env=False) as client:
            # 1. Manually upload one character reference portrait (fan-work workflow).
            upload = client.put(
                f"/characters/{uploaded_char['id']}/ref-image",
                json={
                    "image_base64": base64.b64encode(uploaded_png).decode("ascii"),
                    "content_type": "image/png",
                },
            )
            upload.raise_for_status()
            uploaded_body = upload.json()
            assert uploaded_body["source"] == "uploaded"
            assert uploaded_body["width"] == 240 and uploaded_body["height"] == 320

            # 2. Auto-generate remaining character references without overwriting the uploaded one.
            ref_submit = client.post(
                "/image/character-refs",
                json={"project_id": str(outline.project_id), "overwrite": False},
            )
            ref_submit.raise_for_status()
            assert ref_submit.status_code == 202
            ref_result = wait_for_image_task(client, ref_submit.json()["task_id"])
            assert not ref_result["failed_characters"]
            by_char = {item["name"]: item for item in ref_result["characters"]}
            assert by_char[uploaded_char["name"]]["source"] == "existing"
            assert by_char[uploaded_char["name"]]["ref_image_url"] == uploaded_body["ref_image_url"]
            generated_refs = [
                item for item in ref_result["characters"] if item["source"] == "generated"
            ]
            assert len(generated_refs) == len(cast) - 1

            # 3. Generate all episode storyboard shot images asynchronously.
            shot_submit = client.post(
                "/image/generate",
                json={"episode_id": str(episode_id)},
            )
            shot_submit.raise_for_status()
            assert shot_submit.status_code == 202
            shot_result = wait_for_image_task(client, shot_submit.json()["task_id"])
            assert shot_result["shots"] and not shot_result["failed_shots"]

            project_view = client.get(f"/projects/{outline.project_id}")
            project_view.raise_for_status()
            assert all(item["ref_image_url"] for item in project_view.json()["characters"])

            shots_view = client.get(f"/episodes/{episode_id}/shots")
            shots_view.raise_for_status()

        expected_urls = {item["shot_no"]: item["image_url"] for item in shot_result["shots"]}
        assert expected_urls == {
            item["shot_no"]: item["image_url"] for item in shots_view.json()["shots"]
        }

        with engine.connect() as connection:
            ref_assets = connection.execute(
                select(assets.c.url, assets.c.meta_json).where(
                    assets.c.project_id == outline.project_id,
                    assets.c.kind == "character_ref",
                )
            ).all()
            shot_assets = connection.execute(
                select(assets.c.url, assets.c.meta_json).where(
                    assets.c.project_id == outline.project_id,
                    assets.c.kind == "shot_image",
                )
            ).all()
            ref_calls = connection.execute(
                select(llm_calls.c.id).where(
                    llm_calls.c.purpose == "character_ref",
                    llm_calls.c.ok.is_(True),
                )
            ).all()
            shot_calls = connection.execute(
                select(llm_calls.c.id).where(
                    llm_calls.c.episode_id == episode_id,
                    llm_calls.c.purpose == "shot_image",
                    llm_calls.c.ok.is_(True),
                )
            ).all()

        assert len(ref_assets) == len(cast)
        assert len(shot_assets) == len(expected_urls)
        assert len(ref_calls) >= len(generated_refs)
        assert len(shot_calls) == len(expected_urls)

        for row in shot_assets:
            location = urlsplit(row.url)
            assert location.scheme == "s3" and location.netloc == settings.minio_bucket
            raw = storage.read(location.path[1:])
            content_type, width, height = parse_image_info(raw)
            assert content_type == "image/png"
            assert width * 9 == height * 16
            assert row.meta_json["content_mode"] == "fan"
            assert expected_urls[row.meta_json["shot_no"]] == row.url

        print(
            f"M3 smoke passed: {len(ref_assets)} character refs and "
            f"{len(shot_assets)} 16:9 PNG shots verified from MinIO."
        )
    finally:
        storage.close()
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
