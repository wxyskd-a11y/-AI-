"""M5 selection, recovery, billing and rendering checks."""

import json
import shutil
import subprocess
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app import main
from app.database import make_call_logger
from app.models.tables import assets, episodes, projects, shots, utcnow
from app.models.tables import video_tasks as task_table
from app.providers.image.mock import MockImageProvider
from app.providers.image.png import make_png
from app.providers.storage.base import parse_s3_url
from app.providers.storage.memory import MemoryStorage
from app.providers.video.base import VideoError, VideoResult
from app.providers.video.mock import MockVideoProvider
from app.services import image_tasks, render_tasks, video_tasks
from app.services.media_coordination import EpisodeBusy
from tests.helpers import call_rows


@pytest.fixture
def ready_for_video(engine):
    project, episode = uuid4(), uuid4()
    now = utcnow()
    storage = MemoryStorage()
    image = storage.put("still.png", make_png(96, 128, "test-video"), "image/png")
    with engine.begin() as db:
        db.execute(
            projects.insert().values(
                id=project,
                title="M5",
                aspect_ratio="9:16",
                status="storyboarded",
                created_at=now,
                updated_at=now,
            )
        )
        db.execute(
            episodes.insert().values(
                id=episode,
                project_id=project,
                episode_no=1,
                status="storyboarded",
                created_at=now,
                updated_at=now,
            )
        )
        db.execute(
            shots.insert(),
            [
                {
                    "id": uuid4(),
                    "episode_id": episode,
                    "scene": "场景一 屋内",
                    "visual_prompt": "中近景，画面右边是缓慢亮起来的玻璃屏幕，窗边是蓝色的光线",
                    "shot_no": no,
                    "importance": "high" if no in (1, 2, 3) else "mid",
                    "render_mode": "still_motion" if no == 2 else "ai_video",
                    "motion_preset": "static",
                    "status": "image_done",
                    "image_url": image,
                    "retry_count": 0,
                    "cost": 0,
                    "duration_sec": 0.5,
                    "created_at": now,
                    "updated_at": now,
                }
                for no in range(1, 6)
            ],
        )
    return episode, storage


class RetryVideo:
    name = "fixture"
    model = "billed-retry"

    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    def generate(self, request):
        self.calls += 1
        assert request.aspect_ratio == "9:16"
        assert request.duration_sec == 1
        if self.calls == 1 or self.fail:
            raise VideoError("UPSTREAM_RETRY", retryable=True, cost_usd=0.015, input_units=3)
        return VideoResult(b"test clip", cost_usd=0.02, input_units=3, output_units=10)


def test_m5_http_dedupe_cap_retries_and_costs(engine, ready_for_video, configured_env, monkeypatch):
    episode, storage = ready_for_video
    monkeypatch.setattr(main, "initialize_database", lambda *_: None)
    monkeypatch.setattr(main, "create_engine_for", lambda *_: engine)
    provider = RetryVideo()
    worker = video_tasks.VideoWorker(
        engine, storage, provider, make_call_logger(engine), probe=lambda _: 1
    )
    with TestClient(main.create_app()) as client:
        payload = {"episode_id": str(episode)}
        accepted = client.post("/video/generate", json=payload)
        assert accepted.status_code == 202, accepted.text
        url = accepted.headers["location"]
        assert accepted.json() == client.post("/video/generate", json=payload).json()
        assert (
            client.post("/video/generate", json={**payload, "overwrite": True}).status_code == 409
        )
        assert client.post("/render/episode", json=payload).status_code == 409
        assert client.post("/image/generate", json=payload).status_code == 409
        assert client.post("/voice/synthesize", json=payload).status_code == 409
        assert client.post("/video/generate", json={}).status_code == 422
        assert client.post("/video/generate", json={"episode_id": str(uuid4())}).status_code == 404
        assert client.get("/video/tasks/no").status_code == 422
        assert client.get(f"/video/tasks/{uuid4()}").status_code == 404

        assert worker.run_once()
        completed = client.get(url).json()
        assert completed["status"] == "completed"
        assert completed["result"]["cost_usd"] == 0.035
        assert completed["result"]["warnings"]
        (upgraded,) = completed["result"]["shots"]
        assert upgraded["shot_no"] == 1 and upgraded["status"] == "generated"
        view = client.get(f"/episodes/{episode}/shots").json()
        assert [row["video_url"] for row in view["shots"]] == [upgraded["video_url"]] + [None] * 4

        with engine.connect() as conn:
            cost = conn.execute(select(shots.c.cost).where(shots.c.shot_no == 1)).scalar_one()
            assert float(cost) == 0.035
        ledger = call_rows(engine, "shot_video")
        assert [(row["attempt"], row["ok"]) for row in ledger] == [(1, False), (2, True)]
        assert ledger[0]["prompt_tokens"] == 3 and ledger[1]["completion_tokens"] == 10
        reused = video_tasks.submit(engine, episode)
        assert worker.run_once()
        assert video_tasks.get(engine, reused.task_id).result.shots[0].status == "existing"
        assert provider.calls == 2


def test_failed_overwrite_preserves_previous_clip_and_bills_attempts(engine, ready_for_video):
    episode, storage = ready_for_video
    old = storage.put("old.mp4", b"old clip", "video/mp4")
    with engine.begin() as db:
        db.execute(update(shots).where(shots.c.shot_no == 1).values(video_url=old))
    task = video_tasks.submit(engine, episode, overwrite=True)
    worker = video_tasks.VideoWorker(
        engine, storage, RetryVideo(fail=True), make_call_logger(engine)
    )
    assert worker.run_once()
    failed = video_tasks.get(engine, task.task_id)
    assert failed.status == "failed" and failed.result.cost_usd == 0.045
    assert failed.result.shots[0].video_url == old
    assert failed.result.shots[0].error_code == "UPSTREAM_RETRY"
    assert len(call_rows(engine, "shot_video")) == 3
    with engine.connect() as db:
        assert db.execute(select(shots.c.video_url).where(shots.c.shot_no == 1)).scalar_one() == old
    assert render_tasks.submit(engine, episode).status == "queued"


def test_successful_image_replacement_invalidates_clip(engine, ready_for_video):
    episode, storage = ready_for_video
    old = storage.put("old.mp4", b"old clip", "video/mp4")
    with engine.begin() as db:
        db.execute(update(shots).where(shots.c.shot_no == 1).values(video_url=old))
    task = image_tasks.submit_episode_images(engine, episode, shot_nos=[1])
    worker = image_tasks.ImageWorker(engine, MockImageProvider(), storage, make_call_logger(engine))
    assert worker.run_once()
    assert image_tasks.get(engine, task.task_id).status == "completed"
    with engine.connect() as db:
        row = db.execute(
            select(shots.c.image_url, shots.c.video_url).where(shots.c.shot_no == 1)
        ).one()
    assert row.image_url != storage.url_for("still.png")
    assert row.video_url is None
    assert storage.read("old.mp4") == b"old clip"


def test_no_key_shots_and_recovery(engine, ready_for_video):
    episode, storage = ready_for_video
    with engine.begin() as db:
        db.execute(update(shots).values(importance="mid"))
    task = video_tasks.submit(engine, episode)
    with engine.begin() as db:
        db.execute(
            update(task_table).where(task_table.c.id == task.task_id).values(status="running")
        )
    worker = video_tasks.VideoWorker(engine, storage, RetryVideo(), make_call_logger(engine))
    assert not worker.run_once()
    assert video_tasks.get(engine, task.task_id).error_code == "VIDEO_TASK_INTERRUPTED"
    task = video_tasks.submit(engine, episode)
    assert worker.run_once()
    done = video_tasks.get(engine, task.task_id)
    assert done.status == "completed" and done.result.warnings and done.result.shots == []
    assert call_rows(engine, "shot_video") == []

    image_tasks.submit_episode_images(engine, episode)
    with pytest.raises(EpisodeBusy):
        video_tasks.submit(engine, episode)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg")
def test_mock_clip_mixed_render_and_bad_clip_falls_back(engine, ready_for_video, tmp_path):
    episode, storage = ready_for_video
    logger = make_call_logger(engine)
    key = video_tasks.submit(engine, episode)
    assert video_tasks.VideoWorker(engine, storage, MockVideoProvider(), logger).run_once()
    result = video_tasks.get(engine, key.task_id).result
    assert result.cost_usd == 0
    _, clip_key = parse_s3_url(result.shots[0].video_url)
    clip = storage.read(clip_key)
    assert 0.99 <= video_tasks.inspect_clip(clip) <= 1.05

    for broken in (False, True):
        if broken:
            storage.put(clip_key, clip[:16], "video/mp4")
        task = render_tasks.submit(engine, episode)
        assert render_tasks.RenderWorker(engine, storage).run_once()
        rendered = render_tasks.get(engine, task.task_id)
        assert rendered.status == "completed"
        assert rendered.result.video_shot_count == (0 if broken else 1)
        assert rendered.result.fallback_shot_nos == ([1, 3] if broken else [3])
        video = tmp_path / "episode.mp4"
        video.write_bytes(storage.read(parse_s3_url(rendered.result.video_url)[1]))
        data = json.loads(
            subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_streams",
                    "-show_format",
                    "-of",
                    "json",
                    str(video),
                ]
            )
        )
        assert data["streams"][0]["nb_frames"] == "60"
        assert data["streams"][1]["codec_name"] == "aac"
        assert float(data["format"]["duration"]) == pytest.approx(2.5, abs=0.03)

    with engine.connect() as db:
        assert "shot_video" in db.execute(select(assets.c.kind)).scalars().all()
