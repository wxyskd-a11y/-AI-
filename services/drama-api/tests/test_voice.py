"""M2: voice assignment, per-shot dubbing, storage bookkeeping and the HTTP layer."""

import io
import wave
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

import app.main as main_module
from app.database import make_call_logger
from app.models.tables import assets, characters, shots
from app.models.tables import voice_tasks as voice_tasks_table
from app.providers.llm.fixture import FixtureProvider
from app.providers.storage.base import StorageError
from app.providers.storage.memory import MemoryStorage
from app.providers.tts.base import TTSError
from app.providers.tts.mock import MockTTSProvider
from app.services import script_service, storyboard_service, voice_service, voice_tasks
from app.services.script_service import NotFound
from app.services.voice_tasks import VoiceWorker
from tests.conftest import load_fixture
from tests.helpers import call_rows, seed_outline


@pytest.fixture
def ready(engine, provider_factory):
    """(project_id, episode_id) with outline, script and 15 pending shots."""
    provider = provider_factory("outline_ok", "episode_ok", "storyboard_ok")
    project_id, episode_ids = seed_outline(engine, provider)
    script_service.generate_episode_script(engine, provider, episode_ids[1])
    storyboard_service.split_storyboard(engine, provider, episode_ids[1])
    return project_id, episode_ids[1]


def _shots(engine) -> list[dict]:
    with engine.connect() as connection:
        rows = connection.execute(select(shots).order_by(shots.c.shot_no)).mappings().all()
    return [dict(row) for row in rows]


def _assets(engine) -> list[dict]:
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(select(assets)).mappings().all()]


def _voices(engine) -> dict[str, str | None]:
    with engine.connect() as connection:
        rows = connection.execute(select(characters.c.name, characters.c.voice_id)).all()
    return {name: voice for name, voice in rows}


def _synthesize(engine, episode_id, tts=None, storage=None):
    storage = storage or MemoryStorage()
    outcome = voice_service.synthesize_episode(
        engine, tts or MockTTSProvider(), storage, episode_id, make_call_logger(engine)
    )
    return outcome, storage


# --------------------------------------------------------------------------- #
# Voice assignment
# --------------------------------------------------------------------------- #


def test_assign_gives_every_character_a_distinct_voice(engine, ready):
    project_id, _ = ready

    outcome = voice_service.assign_voices(engine, MockTTSProvider(), project_id)

    voices = _voices(engine)
    assert len(voices) == 4
    assert None not in voices.values()
    assert len(set(voices.values())) == 4
    assert {item.source for item in outcome.assignments} == {"assigned"}
    assert outcome.narrator_voice == MockTTSProvider().narrator_voice
    assert outcome.warnings == []


def test_assign_keeps_existing_voices_on_rerun(engine, ready):
    project_id, _ = ready
    voice_service.assign_voices(engine, MockTTSProvider(), project_id)
    before = _voices(engine)

    outcome = voice_service.assign_voices(engine, MockTTSProvider(), project_id)

    assert _voices(engine) == before
    assert {item.source for item in outcome.assignments} == {"existing"}


def test_assign_override_replaces_voice(engine, ready):
    project_id, _ = ready
    name = next(iter(_voices(engine)))

    outcome = voice_service.assign_voices(
        engine, MockTTSProvider(), project_id, {name: "mock_male_2"}
    )

    assert _voices(engine)[name] == "mock_male_2"
    assert [item.source for item in outcome.assignments if item.character == name] == ["override"]


def test_assign_rejects_unknown_character_voice_or_project(engine, ready):
    project_id, _ = ready
    name = next(iter(_voices(engine)))

    with pytest.raises(ValueError, match="不存在的角色"):
        voice_service.assign_voices(
            engine, MockTTSProvider(), project_id, {"路人甲": "mock_male_1"}
        )
    with pytest.raises(ValueError, match="不在可用列表"):
        voice_service.assign_voices(engine, MockTTSProvider(), project_id, {name: "nope"})
    with pytest.raises(NotFound):
        voice_service.assign_voices(engine, MockTTSProvider(), uuid4())


def test_assign_shares_voices_with_a_warning_when_pool_is_short(engine, ready):
    project_id, _ = ready

    class TwoVoices(MockTTSProvider):
        def list_voices(self):
            return super().list_voices()[:2]

    outcome = voice_service.assign_voices(engine, TwoVoices(), project_id)

    assert len(set(_voices(engine).values())) == 2
    assert len(outcome.warnings) == 2


# --------------------------------------------------------------------------- #
# Dubbing
# --------------------------------------------------------------------------- #


def test_synthesize_dubs_every_shot_and_records_everything(engine, ready):
    project_id, episode_id = ready

    outcome, storage = _synthesize(engine, episode_id)

    rows = _shots(engine)
    voiced = [row for row in rows if row["audio_url"]]
    silent = [row for row in rows if not row["audio_url"]]
    assert voiced and silent  # the fixture has both dialogue and silent shots
    assert outcome.failed_shots == []
    assert {row["status"] for row in rows} == {"audio_done"}
    for row in voiced:
        assert row["audio_url"].startswith("s3://memory-bucket/projects/")
        assert row["audio_url"].endswith(f"shot_{row['shot_no']:03d}.wav")
        assert float(row["duration_sec"]) >= voice_service.MIN_SHOT_SEC
    for row in silent:
        assert float(row["duration_sec"]) == voice_service.SILENT_SHOT_SEC
    assert len(storage.objects) == len(voiced)
    for data, content_type in storage.objects.values():
        assert content_type == "audio/wav"
        with wave.open(io.BytesIO(data), "rb") as handle:
            assert handle.getnframes() > 0

    audio_assets = _assets(engine)
    assert len(audio_assets) == len(voiced)
    assert {item["kind"] for item in audio_assets} == {"shot_audio"}
    assert {item["project_id"] for item in audio_assets} == {project_id}
    first = audio_assets[0]["meta_json"]
    assert first["segments"] and all(seg["end"] > seg["start"] for seg in first["segments"])

    tts_calls = call_rows(engine, "tts")
    assert len(tts_calls) == sum(item.segments for item in outcome.shots)
    assert all(call["ok"] for call in tts_calls)
    assert outcome.total_chars == sum(call["prompt_tokens"] for call in tts_calls)


def test_synthesize_only_retries_requested_shots(engine, ready):
    _, episode_id = ready
    target = next(row["shot_no"] for row in _shots(engine) if row["dialogue_json"])
    result = voice_service.synthesize_episode(
        engine,
        MockTTSProvider(),
        MemoryStorage(),
        episode_id,
        make_call_logger(engine),
        shot_nos={target},
    )
    assert [shot.shot_no for shot in result.shots] == [target]
    assert [row["shot_no"] for row in _shots(engine) if row["audio_url"]] == [target]
    assert all(row["status"] == "pending" for row in _shots(engine) if row["shot_no"] != target)


def test_synthesize_orders_narration_before_dialogue_and_keeps_timings_ascending(engine, ready):
    _, episode_id = ready
    with engine.begin() as connection:
        connection.execute(
            update(shots)
            .where(shots.c.shot_no == 1)
            .values(
                narration="三年前的今天。",
                dialogue_json=[{"speaker": "林晚", "text": "我回来了。"}],
            )
        )

    _synthesize(engine, episode_id)

    meta = next(item["meta_json"] for item in _assets(engine) if item["meta_json"]["shot_no"] == 1)
    assert [seg["speaker"] for seg in meta["segments"]] == ["旁白", "林晚"]
    assert meta["segments"][0]["end"] < meta["segments"][1]["start"]
    assert meta["segments"][0]["voice_id"] == MockTTSProvider().narrator_voice


def test_synthesize_is_idempotent(engine, ready):
    _, episode_id = ready
    storage = MemoryStorage()
    first, _ = _synthesize(engine, episode_id, storage=storage)
    objects = set(storage.objects)
    assets_before = len(_assets(engine))

    second, _ = _synthesize(engine, episode_id, storage=storage)

    assert set(storage.objects) == objects
    assert len(_assets(engine)) == assets_before
    durations = [item.duration_sec for item in first.shots]
    assert [item.duration_sec for item in second.shots] == durations


def test_synthesize_does_not_undo_later_pipeline_stages(engine, ready):
    _, episode_id = ready
    with engine.begin() as connection:
        connection.execute(update(shots).where(shots.c.shot_no == 1).values(status="image_done"))

    _synthesize(engine, episode_id)

    rows = _shots(engine)
    assert rows[0]["status"] == "image_done"
    assert rows[1]["status"] == "audio_done"


def test_unknown_speaker_falls_back_to_narrator_with_warning(engine, ready):
    _, episode_id = ready
    with engine.begin() as connection:
        connection.execute(
            update(shots)
            .where(shots.c.shot_no == 1)
            .values(narration=None, dialogue_json=[{"speaker": "路人甲", "text": "让一让。"}])
        )

    outcome, _ = _synthesize(engine, episode_id)

    assert any("路人甲" in warning for warning in outcome.warnings)
    meta = next(item["meta_json"] for item in _assets(engine) if item["meta_json"]["shot_no"] == 1)
    assert meta["segments"][0]["voice_id"] == MockTTSProvider().narrator_voice


class _FlakyTTS(MockTTSProvider):
    """Fails every time for texts containing ``bad``; fails once for ``flaky``."""

    def __init__(self, bad: str = "", flaky: str = ""):
        self.bad, self.flaky, self.seen = bad, flaky, 0

    def synthesize(self, text, voice_id, *, emotion=None):
        if self.bad and self.bad in text:
            raise TTSError("provider down")
        if self.flaky and self.flaky in text:
            self.seen += 1
            if self.seen == 1:
                raise TTSError("transient")
        return super().synthesize(text, voice_id, emotion=emotion)


def test_transient_tts_error_is_retried(engine, ready):
    _, episode_id = ready
    with engine.begin() as connection:
        connection.execute(
            update(shots)
            .where(shots.c.shot_no == 1)
            .values(narration="只失败一次", dialogue_json=[])
        )

    outcome, _ = _synthesize(engine, episode_id, tts=_FlakyTTS(flaky="只失败一次"))

    assert outcome.failed_shots == []
    attempts = [call for call in call_rows(engine, "tts") if not call["ok"]]
    assert len(attempts) == 1


def test_persistent_tts_error_marks_only_that_shot_failed(engine, ready):
    _, episode_id = ready
    with engine.begin() as connection:
        connection.execute(
            update(shots).where(shots.c.shot_no == 1).values(narration="一直失败", dialogue_json=[])
        )

    outcome, _ = _synthesize(engine, episode_id, tts=_FlakyTTS(bad="一直失败"))

    rows = _shots(engine)
    assert outcome.failed_shots == [1]
    assert rows[0]["status"] == "failed"
    assert rows[0]["retry_count"] == 1
    assert rows[0]["audio_url"] is None
    assert rows[1]["status"] == "audio_done"  # the rest of the episode still gets dubbed
    failures = [call for call in call_rows(engine, "tts") if not call["ok"]]
    assert len(failures) == voice_service.TTS_ATTEMPTS
    assert any("镜头 1" in warning for warning in outcome.warnings)


def test_redub_failure_keeps_existing_audio_and_stage(engine, ready):
    _, episode_id = ready
    _, storage = _synthesize(engine, episode_id)
    previous = _shots(engine)[0]
    with engine.begin() as connection:
        connection.execute(
            update(shots)
            .where(shots.c.id == previous["id"])
            .values(narration="一直失败", dialogue_json=[], status="image_done")
        )

    task = voice_tasks.submit(engine, episode_id)
    worker = VoiceWorker(engine, _FlakyTTS(bad="一直失败"), storage, make_call_logger(engine))
    assert worker.run_once()
    done = voice_tasks.get(engine, task.task_id)
    assert done.status == "partial_failed"
    assert done.result.failed_shots == [1]
    assert done.result.shots[0].audio_url == previous["audio_url"]
    latest = _shots(engine)[0]
    assert latest["status"] == "image_done"
    assert latest["audio_url"] == previous["audio_url"]
    assert latest["retry_count"] == previous["retry_count"] + 1


def test_interrupted_job_is_marked_failed_without_replaying(engine, ready):
    _, episode_id = ready
    task = voice_tasks.submit(engine, episode_id)
    with engine.begin() as connection:
        connection.execute(
            voice_tasks_table.update()
            .where(voice_tasks_table.c.id == task.task_id)
            .values(status="running")
        )

    worker = VoiceWorker(engine, MockTTSProvider(), MemoryStorage(), make_call_logger(engine))
    assert not worker.run_once()
    interrupted = voice_tasks.get(engine, task.task_id)
    assert interrupted.status == "failed"
    assert interrupted.error_code == "VOICE_TASK_INTERRUPTED"
    assert call_rows(engine, "tts") == []
    assert voice_tasks.submit(engine, episode_id).task_id != task.task_id


def test_get_task_validates_identifier_and_reports_missing(client):
    invalid = client.get("/voice/tasks/not-a-uuid")
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"
    missing = client.get(f"/voice/tasks/{uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "NOT_FOUND"


def test_storage_failure_marks_shot_failed(engine, ready):
    _, episode_id = ready

    class BrokenStorage(MemoryStorage):
        def put(self, key, data, content_type):
            raise StorageError("对象存储不可达")

    outcome, _ = _synthesize(engine, episode_id, storage=BrokenStorage())

    assert outcome.failed_shots
    assert _assets(engine) == []


def test_synthesize_requires_existing_episode_with_shots(engine, provider_factory):
    with pytest.raises(NotFound):
        _synthesize(engine, uuid4())

    provider = provider_factory("outline_ok")
    _project_id, episode_ids = seed_outline(engine, provider)
    with pytest.raises(ValueError, match="分镜"):
        _synthesize(engine, episode_ids[1])


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #


@pytest.fixture
def client(engine, configured_env, monkeypatch):
    provider = FixtureProvider(
        [load_fixture("outline_ok"), load_fixture("episode_ok"), load_fixture("storyboard_ok")]
    )
    provider._backoff = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    def factory(**kwargs):
        provider.call_logger = kwargs.get("call_logger")
        return provider

    monkeypatch.setattr(main_module, "initialize_database", lambda settings: None)
    monkeypatch.setattr(main_module, "create_engine_for", lambda settings: engine)
    monkeypatch.setattr(main_module, "DeepSeekProvider", factory)
    monkeypatch.setattr("app.routers.health.check_database", lambda settings: True)

    with TestClient(main_module.create_app()) as test_client:
        test_client.app.state.storage = MemoryStorage()
        yield test_client


def test_http_chain_assign_then_synthesize(client, engine):
    outline = client.post(
        "/script/outline",
        json={
            "genre": "重生逆袭",
            "premise": "被未婚夫与闺蜜联手害死的林晚重生回订婚宴当晚，她决定先一步掀了桌子。",
            "episode_count": 3,
            "target_duration_sec": 72,
        },
    ).json()
    episode_id = outline["episodes"][0]["episode_id"]
    assert client.post("/script/episode", json={"episode_id": episode_id}).status_code == 200
    assert client.post("/storyboard/split", json={"episode_id": episode_id}).status_code == 200

    assigned = client.post("/voice/assign", json={"project_id": outline["project_id"]})
    assert assigned.status_code == 200, assigned.text
    assert len(assigned.json()["assignments"]) == 4

    dubbed = client.post("/voice/synthesize", json={"episode_id": episode_id})
    assert dubbed.status_code == 202, dubbed.text
    accepted = dubbed.json()
    location = dubbed.headers["location"]
    assert location == f"/voice/tasks/{accepted['task_id']}"
    assert accepted["status"] == "queued"
    assert client.get(location).json()["result"] is None
    repeated = client.post("/voice/synthesize", json={"episode_id": episode_id})
    assert repeated.json()["task_id"] == accepted["task_id"]
    assert not client.app.state.storage.objects

    state = client.app.state
    worker = VoiceWorker(engine, state.tts, state.storage, state.call_logger)
    assert worker.run_once()
    completed = client.get(location).json()
    assert completed["status"] == "completed"
    body = completed["result"]
    assert body["failed_shots"] == []
    assert len(body["shots"]) == 15
    assert body["total_chars"] > 0
    assert body["cost_usd"] == 0
    assert any(item["audio_url"] for item in body["shots"])
    assert client.app.state.storage.objects
    read_back = client.get(f"/episodes/{episode_id}/shots").json()["shots"]
    assert [shot["audio_url"] for shot in read_back] == [
        shot["audio_url"] for shot in body["shots"]
    ]


@pytest.mark.parametrize(
    "path, payload, status, code",
    [
        ("/voice/assign", {"project_id": str(uuid4())}, 404, "NOT_FOUND"),
        ("/voice/synthesize", {"episode_id": str(uuid4())}, 404, "NOT_FOUND"),
        ("/voice/assign", {"project_id": "not-a-uuid"}, 422, "VALIDATION_ERROR"),
        ("/voice/synthesize", {}, 422, "VALIDATION_ERROR"),
        ("/voice/synthesize", {"episode_id": str(uuid4()), "extra": 1}, 422, "VALIDATION_ERROR"),
    ],
)
def test_http_error_codes(client, path, payload, status, code):
    response = client.post(path, json=payload)

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
