"""M4 tests with in-memory storage and real FFmpeg for controlled inputs."""

import json
import shutil
import subprocess
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

import app.main as main_module
from app.models.tables import assets, episodes, projects, render_tasks, shots, utcnow
from app.providers.image.png import make_png
from app.providers.storage.memory import MemoryStorage
from app.providers.tts.wav import make_wav
from app.services import image_tasks, voice_tasks
from app.services import render_tasks as render_service
from app.services.media_coordination import EpisodeBusy
from app.services.render_media import Caption, RenderedFiles, RenderShot, make_ass, render_files
from app.services.render_tasks import RenderWorker

CUE = "测试字幕 {样式}\\N"
MOTIONS = [
    "static",
    "push_in",
    "pull_out",
    "pan_left",
    "pan_right",
    "tilt_up",
    "tilt_down",
    "shake",
]


@pytest.fixture
def ready(engine):
    storage = MemoryStorage()
    project_id, episode_id = uuid4(), uuid4()
    stamp = utcnow()
    image = storage.put("still.png", make_png(160, 240, "render"), "image/png")
    wav = make_wav(b"\x00\x0a" * 8000)
    audio = storage.put("voice.wav", wav, "audio/wav")
    with engine.begin() as db:
        db.execute(
            projects.insert().values(
                id=project_id,
                title="sample",
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        db.execute(
            episodes.insert().values(
                id=episode_id,
                project_id=project_id,
                episode_no=1,
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        db.execute(
            shots.insert(),
            [
                {
                    "id": uuid4(),
                    "episode_id": episode_id,
                    "shot_no": number,
                    "importance": "mid",
                    "render_mode": "still_motion",
                    "status": "image_done",
                    "retry_count": 0,
                    "narration": narration,
                    "duration_sec": 0.75,
                    "motion_preset": motion,
                    "audio_url": audio_url,
                    "image_url": image,
                    "created_at": stamp,
                    "updated_at": stamp,
                }
                for number, narration, audio_url, motion in (
                    (1, None, None, "static"),
                    (2, CUE, audio, "push_in"),
                )
            ],
        )
        db.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="shot_audio",
                url=audio,
                meta_json={
                    "episode_id": str(episode_id),
                    "shot_no": 2,
                    "audio_duration_sec": 0.5,
                    "segments": [{"text": CUE, "start": 0.05, "end": 0.45}],
                },
                created_at=stamp,
                updated_at=stamp,
            )
        )
    return episode_id, storage


def fake_renderer(directory, timeline, aspect, read):
    assert [shot.number for shot in timeline] == [1, 2]
    assert timeline[0].audio_url is None
    assert timeline[1].captions == (Caption(0.05, 0.45, CUE),)
    assert read(timeline[1].audio_url)[:4] == b"RIFF"
    video = directory / "test.mp4"
    video.write_bytes(b"video")
    srt = directory / "test.srt"
    srt.write_bytes(b"subtitle")
    return RenderedFiles(video, srt, 1)


def test_render_http_queue_dedup_and_publishes_after_success(
    engine, configured_env, monkeypatch, ready
):
    episode_id, storage = ready
    monkeypatch.setattr(main_module, "initialize_database", lambda *_: None)
    monkeypatch.setattr(main_module, "create_engine_for", lambda *_: engine)
    with TestClient(main_module.create_app()) as client:
        payload = {"episode_id": str(episode_id)}
        accepted = client.post("/render/episode", json=payload)
        assert accepted.status_code == 202, accepted.text
        location = accepted.headers["location"]
        assert accepted.json()["status"] == "queued"
        assert client.post("/render/episode", json=payload).json() == accepted.json()
        assert client.get(location).json()["result"] is None
        assert client.post("/voice/synthesize", json=payload).status_code == 409
        assert client.post("/image/generate", json=payload).status_code == 409

        assert RenderWorker(engine, storage, fake_renderer).run_once()
        completed = client.get(location)
        assert completed.status_code == 200
        assert completed.json()["status"] == "completed"
        result = completed.json()["result"]
        assert result["subtitle_count"] == 1
        assert result["duration_sec"] == 1.5
        assert result["video_url"].endswith("/episode.mp4")
        assert result["subtitle_url"].endswith("/episode.srt")
        with engine.connect() as db:
            assert db.execute(select(shots.c.status)).scalars().all() == ["rendered"] * 2
            assert db.execute(select(episodes.c.status)).scalar_one() == "rendered"
            assert set(db.execute(select(assets.c.kind)).scalars()) == {
                "shot_audio",
                "episode_video",
                "episode_subtitle",
            }
        assert client.get(f"/render/tasks/{uuid4()}").status_code == 404
        assert client.get("/render/tasks/invalid").status_code == 422
        assert client.post("/render/episode", json={}).status_code == 422
        assert client.post("/render/episode", json={"episode_id": str(uuid4())}).status_code == 404


def test_render_rejects_incomplete_media_and_active_upstream(engine, ready):
    episode_id, _ = ready
    with engine.begin() as connection:
        connection.execute(update(shots).where(shots.c.shot_no == 2).values(image_url=None))
    with pytest.raises(ValueError, match="镜头缺少图片"):
        render_service.submit(engine, episode_id)
    voice_tasks.submit(engine, episode_id)
    image_tasks.submit_episode_images(engine, episode_id)
    with pytest.raises(EpisodeBusy, match="配音和生图"):
        render_service.submit(engine, episode_id)


def test_missing_object_marks_task_failed_and_preserves_input(engine, ready):
    episode_id, _ = ready
    task = render_service.submit(engine, episode_id)
    assert RenderWorker(engine, MemoryStorage()).run_once()
    status = render_service.get(engine, task.task_id)
    assert status.status == "failed"
    assert status.error_code == "RENDER_STORAGE_ERROR"
    with engine.connect() as connection:
        assert connection.execute(select(shots.c.status)).scalars().all() == ["image_done"] * 2
        assert connection.execute(select(assets.c.kind)).scalars().all() == ["shot_audio"]


def test_interrupted_render_is_recoverable(engine, ready):
    episode_id, storage = ready
    task = render_service.submit(engine, episode_id)
    with engine.begin() as connection:
        connection.execute(update(render_tasks).values(status="running"))
    assert not RenderWorker(engine, storage, fake_renderer).run_once()
    assert render_service.get(engine, task.task_id).error_code == "RENDER_INTERRUPTED"
    assert render_service.submit(engine, episode_id).task_id != task.task_id


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg")
@pytest.mark.parametrize("aspect,size", [("16:9", (1280, 720)), ("9:16", (720, 1280))])
def test_ffmpeg_renders_24_fps_with_audio_and_burned_captions(tmp_path, aspect, size):
    still = make_png(220, 300, "motion")
    audio = make_wav(b"\x00\x0a" * 8000)
    timeline = [
        RenderShot(1, 13, "static", "still", None, ()),
        RenderShot(2, 15, "push_in", "still", "voice", (Caption(0.05, 0.45, CUE),)),
    ]
    rendered = render_files(tmp_path, timeline, aspect, {"still": still, "voice": audio}.get)
    video, srt = rendered.video, rendered.subtitle
    assert rendered.subtitle_count == 1
    assert "00:00:00,592 --> 00:00:00,992" in srt.read_text(encoding="utf-8")
    assert "｛样式｝＼N" in make_ass(timeline[1].captions, *size)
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
                str(video),
            ]
        )
    )
    picture, sound = probe["streams"]
    assert (picture["width"], picture["height"]) == size
    assert picture["codec_name"] == "h264" and picture["avg_frame_rate"] == "24/1"
    assert picture["nb_frames"] == "28"
    assert sound["codec_name"] == "aac" and sound["sample_rate"] == "48000"
    assert float(probe["format"]["duration"]) == pytest.approx(28 / 24, abs=0.03)

    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    plain = render_files(
        plain_dir,
        [timeline[0], RenderShot(2, 15, "push_in", "still", "voice", ())],
        aspect,
        {"still": still, "voice": audio}.get,
    )

    def picture_at(path, seconds):
        return subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-ss",
                seconds,
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-map",
                "0:v:0",
                "-f",
                "md5",
                "-",
            ]
        )

    assert picture_at(video, "0.7") != picture_at(plain.video, "0.7")
    assert picture_at(plain.video, "0.65") != picture_at(plain.video, "1.0")


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg")
def test_ffmpeg_accepts_all_motion_presets(tmp_path):
    still = make_png(140, 100, "presets")
    timeline = [RenderShot(i, 3, motion, "still", None, ()) for i, motion in enumerate(MOTIONS, 1)]
    rendered = render_files(tmp_path, timeline, "16:9", lambda _: still)
    assert rendered.video.stat().st_size > 0
