"""Unit and HTTP tests for M3 image prompts, ref uploads, async worker, and M2/M3 interop."""

from __future__ import annotations

import base64
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.database import make_call_logger
from app.main import create_app
from app.models.script import OutlineRequest
from app.models.tables import assets, characters, image_tasks, llm_calls, shots, utcnow
from app.providers.image.base import ImageError, ImageRequest, ImageResult
from app.providers.image.mock import MockImageProvider
from app.providers.image.png import make_png, parse_image_info
from app.providers.storage.memory import MemoryStorage
from app.providers.tts.mock import MockTTSProvider
from app.services import image_service, script_service, storyboard_service, voice_service
from app.services import image_tasks as image_task_service
from app.services.image_prompt import (
    MAX_REF_IMAGES,
    build_character_ref_prompt,
    build_shot_image_prompt,
    match_shot_characters,
)
from app.services.image_tasks import ImageWorker


def _seed_fan_episode(engine, provider_factory, *, aspect_ratio: str = "16:9"):
    provider = provider_factory("outline_ok", "episode_ok", "storyboard_ok")
    outline = script_service.create_outline(
        engine,
        provider,
        OutlineRequest(
            genre="科幻二创",
            premise="废墟夜雨中的护送行动遭遇伏击",
            episode_count=3,
            style_notes="二次元动画赛璐璐厚涂质感，冷调工业废土光影",
            aspect_ratio=aspect_ratio,
            target_duration_sec=72,
            content_mode="fan",
        ),
    )
    ep_id = outline.episode_ids[1]
    script_service.generate_episode_script(engine, provider, ep_id)
    storyboard_service.split_storyboard(engine, provider, ep_id)
    return outline.project_id, ep_id


def test_prompt_assembler_character_matching_and_fan_mode():
    cast = [
        {"id": uuid4(), "name": "陈", "appearance_prompt": "龙角长马尾，深蓝制服"},
        {"id": uuid4(), "name": "陈晖洁", "appearance_prompt": "长黑发龙角，龙门近卫局制服"},
        {"id": uuid4(), "name": "阿米娅", "appearance_prompt": "棕发兔耳，罗德岛蓝色外套"},
    ]
    shot = {
        "scene": "场景1 切城街角",
        "shot_size": "medium",
        "visual_prompt": "陈晖洁持刀挡在雨幕前方，警惕观察街口。",
        "dialogue_json": [{"speaker": "阿米娅", "text": "小心右侧！", "emotion": "焦急"}],
    }
    matched = match_shot_characters(shot, cast)
    # Longer name "陈晖洁" must not also match shorter substring "陈".
    assert [c["name"] for c in matched] == ["陈晖洁", "阿米娅"]

    fan_project = {
        "aspect_ratio": "16:9",
        "content_mode": "fan",
        "style_notes": "明日方舟冷调废土动画风",
    }
    prompt_fan = build_shot_image_prompt(fan_project, shot, matched, ["阿米娅"])
    assert "16:9" in prompt_fan
    assert "15%" in prompt_fan
    assert "陈晖洁：长黑发龙角" in prompt_fan
    assert "阿米娅（已提供该角色参考图" in prompt_fan
    assert "明日方舟冷调废土动画风" in prompt_fan
    assert "二创一致性要求" in prompt_fan
    assert "禁止" in prompt_fan and "文字" in prompt_fan

    orig_project = {"aspect_ratio": "9:16", "content_mode": "original", "style_notes": ""}
    prompt_orig = build_shot_image_prompt(orig_project, shot, matched, [])
    assert "9:16" in prompt_orig
    assert "竖构图" in prompt_orig
    assert "二创一致性要求" not in prompt_orig

    ref_prompt = build_character_ref_prompt(fan_project, cast[2])
    assert "阿米娅" in ref_prompt and "棕发兔耳" in ref_prompt and "二创角色设定要求" in ref_prompt


def test_upload_character_ref_and_overwrite_cleanup(engine, provider_factory):
    project_id, _ = _seed_fan_episode(engine, provider_factory)
    cast = script_service.get_characters(engine, project_id)
    char = cast[0]
    storage = MemoryStorage()

    png_bytes = make_png(240, 320, "portrait-v1")
    b64 = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
    out1 = image_service.upload_character_ref(
        engine, storage, char["id"], image_base64=b64, declared_content_type="image/png"
    )
    assert out1.width == 240 and out1.height == 320
    assert out1.ref_image_url.endswith(f"/characters/{char['id']}/ref.png")

    # Re-upload with JPEG replaces the asset row instead of duplicating it.
    jpeg_bytes = (
        b"\xff\xd8\xff\xc0\x00\x11\x08\x01\x00\x00\xc8"
        b"\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00\xff\xd9"
    )
    out2 = image_service.upload_character_ref(
        engine,
        storage,
        char["id"],
        image_base64=base64.b64encode(jpeg_bytes).decode("ascii"),
        declared_content_type="image/jpeg",
    )
    assert out2.ref_image_url.endswith(f"/characters/{char['id']}/ref.jpg")
    with engine.connect() as conn:
        rows = conn.execute(
            select(assets.c.url, assets.c.meta_json).where(
                assets.c.project_id == project_id, assets.c.kind == "character_ref"
            )
        ).all()
        ref_url = conn.execute(
            select(characters.c.ref_image_url).where(characters.c.id == char["id"])
        ).scalar_one()
    assert len(rows) == 1
    assert rows[0].url == out2.ref_image_url == ref_url
    assert rows[0].meta_json["source"] == "uploaded"


def test_character_refs_preserves_uploaded_and_episode_injects_refs(engine, provider_factory):
    project_id, ep_id = _seed_fan_episode(engine, provider_factory)
    cast = script_service.get_characters(engine, project_id)
    storage = MemoryStorage()
    call_logger = make_call_logger(engine)

    # Upload ref for cast[0]
    portrait = make_png(240, 320, "uploaded-hero")
    uploaded = image_service.upload_character_ref(
        engine, storage, cast[0]["id"], image_base64=base64.b64encode(portrait).decode("ascii")
    )

    seen_requests: list[ImageRequest] = []

    class RecordingMock(MockImageProvider):
        def generate(self, request: ImageRequest) -> ImageResult:
            seen_requests.append(request)
            return super().generate(request)

    provider = RecordingMock()

    # Generate refs without overwrite -> cast[0] stays existing, others generated.
    ref_out = image_service.generate_character_refs(
        engine, provider, storage, project_id, call_logger, overwrite=False, sleep_fn=lambda _: None
    )
    assert not ref_out.failed_characters
    by_name = {item.name: item for item in ref_out.characters}
    assert by_name[cast[0]["name"]].source == "existing"
    assert by_name[cast[0]["name"]].ref_image_url == uploaded.ref_image_url
    assert sum(1 for item in ref_out.characters if item.source == "generated") == len(cast) - 1

    # Generate episode shot images -> verify ref images were read from storage and passed in.
    seen_requests.clear()
    shot_out = image_service.generate_episode_images(
        engine, provider, storage, ep_id, call_logger, sleep_fn=lambda _: None
    )
    assert shot_out.shots and not shot_out.failed_shots
    assert any(req.ref_images for req in seen_requests)
    assert all(len(req.ref_images) <= MAX_REF_IMAGES for req in seen_requests)
    assert all("二创一致性要求" in req.prompt for req in seen_requests)
    for item in shot_out.shots:
        assert item.image_url and item.status == "image_done"
        assert (item.width, item.height) == (320, 180)
        key = item.image_url.split(f"s3://{storage.bucket}/", 1)[1]
        assert parse_image_info(storage.read(key)) == ("image/png", 320, 180)


def test_partial_failure_retries_and_crash_recovery(engine, provider_factory):
    project_id, ep_id = _seed_fan_episode(engine, provider_factory)
    storage = MemoryStorage()
    call_logger = make_call_logger(engine)

    # First, simulate a crashed running task in image_tasks.
    stale_id = uuid4()
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(
            image_tasks.insert().values(
                id=stale_id,
                task_type="character_refs",
                project_id=project_id,
                episode_id=None,
                params={},
                status="running",
                created_at=now,
                updated_at=now,
            )
        )

    attempts_on_shot2 = 0

    class FlakyProvider(MockImageProvider):
        def generate(self, request: ImageRequest) -> ImageResult:
            nonlocal attempts_on_shot2
            if "场景1" in request.prompt and attempts_on_shot2 < 3:
                attempts_on_shot2 += 1
                raise ImageError("429 rate limited", retryable=True, status_code=429)
            return super().generate(request)

    task = image_task_service.submit_episode_images(engine, ep_id, shot_nos=[1, 2])
    # Duplicate submission while queued returns same task_id.
    dup = image_task_service.submit_episode_images(engine, ep_id, shot_nos=[1, 2])
    assert dup.task_id == task.task_id

    worker = ImageWorker(engine, FlakyProvider(), storage, call_logger, sleep_fn=lambda _: None)
    assert worker.run_once() is True

    # Stale running task was marked interrupted.
    stale = image_task_service.get(engine, stale_id)
    assert stale.status == "failed" and stale.error_code == "IMAGE_TASK_INTERRUPTED"

    done = image_task_service.get(engine, task.task_id)
    assert done.status in {"partial_failed", "completed"}
    assert done.result is not None
    # Verify retry attempts were logged in llm_calls.
    with engine.connect() as conn:
        failed_logs = conn.execute(
            select(llm_calls.c.attempt, llm_calls.c.ok).where(
                llm_calls.c.episode_id == ep_id, llm_calls.c.purpose == "shot_image"
            )
        ).all()
    assert any(not row.ok for row in failed_logs)
    assert any(row.ok for row in failed_logs)


def test_m2_and_m3_interoperability_preserves_urls_status_and_cost(engine, provider_factory):
    _, ep_id = _seed_fan_episode(engine, provider_factory)
    storage = MemoryStorage()
    call_logger = make_call_logger(engine)
    tts = MockTTSProvider()

    class PricedImageProvider(MockImageProvider):
        def generate(self, request: ImageRequest) -> ImageResult:
            base = super().generate(request)
            return ImageResult(
                data=base.data,
                content_type=base.content_type,
                width=base.width,
                height=base.height,
                cost_usd=0.039,
                prompt_tokens=100,
                output_tokens=1290,
                model="priced-mock",
            )

    # Order 1: M2 dubbing first, then M3 images.
    voice_service.synthesize_episode(engine, tts, storage, ep_id, call_logger)
    image_service.generate_episode_images(
        engine, PricedImageProvider(), storage, ep_id, call_logger, sleep_fn=lambda _: None
    )

    rows = storyboard_service.list_shots(engine, ep_id)
    assert all(row["image_url"] for row in rows)
    assert all(row["duration_sec"] and row["duration_sec"] >= 2.0 for row in rows)
    assert all(row["status"] == "image_done" for row in rows)
    assert all(float(row["cost"]) >= 0.039 for row in rows)

    # Order 2: Re-running M2 after M3 must NOT erase image_url, image_done status, or image cost!
    voice_service.synthesize_episode(engine, tts, storage, ep_id, call_logger)
    rows_after = storyboard_service.list_shots(engine, ep_id)
    assert all(row["image_url"] for row in rows_after)
    assert all(row["status"] == "image_done" for row in rows_after)
    assert all(float(row["cost"]) >= 0.039 for row in rows_after)

    # Shot already in 'rendered' must never regress.
    first_id = rows_after[0]["id"]
    with engine.begin() as conn:
        conn.execute(update(shots).where(shots.c.id == first_id).values(status="rendered"))
    image_service.generate_episode_images(
        engine,
        MockImageProvider(),
        storage,
        ep_id,
        call_logger,
        shot_nos=[rows_after[0]["shot_no"]],
        sleep_fn=lambda _: None,
    )
    refreshed = storyboard_service.list_shots(engine, ep_id)
    assert refreshed[0]["status"] == "rendered"


def test_http_endpoints_end_to_end(engine, provider_factory, configured_env, monkeypatch):
    storage = MemoryStorage()
    image_provider = MockImageProvider()
    call_logger = make_call_logger(engine)

    monkeypatch.setattr("app.main.initialize_database", lambda _settings: None)
    monkeypatch.setattr("app.main.create_engine_for", lambda _settings: engine)
    monkeypatch.setattr("app.main.S3Storage", lambda **_kwargs: storage)
    monkeypatch.setattr("app.main.build_image_provider", lambda *_args, **_kwargs: image_provider)
    monkeypatch.setattr(engine, "dispose", lambda: None)

    project_id, ep_id = _seed_fan_episode(engine, provider_factory)
    cast = script_service.get_characters(engine, project_id)

    app = create_app()
    with TestClient(app) as client:
        # Bad base64 returns 400 INVALID_REQUEST
        bad = client.put(
            f"/characters/{cast[0]['id']}/ref-image",
            json={"image_base64": "!!!not-base64!!!"},
        )
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] == "INVALID_REQUEST"

        # Valid upload returns 200
        portrait = make_png(200, 300, "http-portrait")
        up = client.put(
            f"/characters/{cast[0]['id']}/ref-image",
            json={
                "image_base64": base64.b64encode(portrait).decode("ascii"),
                "content_type": "image/png",
            },
        )
        assert up.status_code == 200
        assert up.json()["source"] == "uploaded"

        # Submit character refs task -> 202 + Location
        ref_resp = client.post(
            "/image/character-refs",
            json={"project_id": str(project_id), "overwrite": False},
        )
        assert ref_resp.status_code == 202
        ref_task_id = ref_resp.json()["task_id"]
        assert ref_resp.headers["location"] == f"/image/tasks/{ref_task_id}"

        # Submit episode shots task -> 202 + Location
        shot_resp = client.post("/image/generate", json={"episode_id": str(ep_id)})
        assert shot_resp.status_code == 202
        shot_task_id = shot_resp.json()["task_id"]
        assert shot_resp.headers["location"] == f"/image/tasks/{shot_task_id}"

        # Drain both queued tasks via worker
        worker = ImageWorker(engine, image_provider, storage, call_logger, sleep_fn=lambda _: None)
        assert worker.run_once() is True
        assert worker.run_once() is True
        assert worker.run_once() is False

        assert client.get(f"/image/tasks/{ref_task_id}").json()["status"] == "completed"
        assert client.get(f"/image/tasks/{shot_task_id}").json()["status"] == "completed"

        # Verify GET /projects/{id} and GET /episodes/{id}/shots include M3 fields
        proj_body = client.get(f"/projects/{project_id}").json()
        assert all(c["ref_image_url"] for c in proj_body["characters"])
        assert all("voice_id" in c for c in proj_body["characters"])

        shots_body = client.get(f"/episodes/{ep_id}/shots").json()
        assert all(s["image_url"] for s in shots_body["shots"])

        # Missing task returns 404
        assert client.get(f"/image/tasks/{uuid4()}").status_code == 404
