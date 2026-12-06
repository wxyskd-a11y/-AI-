"""Final render handoff with mocked Gemini and real persisted review state."""

import base64
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from app.models.final_review import FinalReport, HumanDecision
from app.models.tables import episodes, projects, render_tasks, utcnow
from app.providers.final_review import GeminiFinalReviewer
from app.providers.storage.memory import MemoryStorage
from app.routers.dova_bgm import router as dova_router
from app.routers.final_review import router
from app.services import final_review
from fastapi import FastAPI
from fastapi.testclient import TestClient


def seed_render(engine, storage):
    project_id, episode_id, render_id = uuid4(), uuid4(), uuid4()
    stamp = utcnow()
    result = {
        "video_url": storage.put("video.mp4", b"test video", "video/mp4"),
        "subtitle_url": storage.put("episode.srt", b"speaker line", "text/plain"),
        "duration_sec": 5.0,
        "width": 1920,
        "height": 1080,
        "fps": 24,
        "shot_count": 2,
        "subtitle_count": 1,
    }
    with engine.begin() as conn:
        conn.execute(
            projects.insert().values(
                id=project_id, title="成片", status="active", created_at=stamp, updated_at=stamp
            )
        )
        conn.execute(
            episodes.insert().values(
                id=episode_id,
                project_id=project_id,
                episode_no=1,
                status="rendered",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            render_tasks.insert().values(
                id=render_id,
                episode_id=episode_id,
                status="completed",
                result=result,
                created_at=stamp,
                updated_at=stamp,
            )
        )
    return episode_id, render_id


def test_ai_report_waits_for_human_and_cannot_approve_an_old_cut(engine):
    storage = MemoryStorage()
    episode_id, render_id = seed_render(engine, storage)
    with engine.begin() as conn:
        final_review.enqueue(conn, render_id, episode_id)
    app = FastAPI()
    app.include_router(router)
    app.state.engine = engine
    app.state.storage = storage
    with TestClient(app) as client:
        url = f"/final-review/jobs/{render_id}"
        assert client.get("/final-review").status_code == 200
        assert client.get(url).json()["status"] == "queued"
        assert client.post(url + "/decision", json={"status": "approved"}).status_code == 409

        class MockReviewer:
            def review(self, video, srt, duration, episode):
                assert (video, srt, duration, episode) == (
                    b"test video",
                    "speaker line",
                    5.0,
                    episode_id,
                )
                return FinalReport(
                    summary="字幕需要校对",
                    findings=[
                        {
                            "category": "subtitle",
                            "severity": "blocking",
                            "at_sec": 2,
                            "explanation": "错字",
                        }
                    ],
                )

        assert final_review.FinalReviewWorker(engine, storage, MockReviewer()).run_once()
        reviewed = client.get(url).json()
        assert reviewed["status"] == "awaiting_human"
        assert reviewed["report"]["findings"][0]["at_sec"] == 2
        assert client.get(url + "/video").content == b"test video"
        chunk = client.get(url + "/video", headers={"Range": "bytes=2-5"})
        assert chunk.status_code == 206 and chunk.content == b"st v"
        assert chunk.headers["Content-Range"] == "bytes 2-5/10"
        assert client.get(url + "/video", headers={"Range": "bytes=100-"}).status_code == 416
        assert client.get(url + "/subtitles").content == b"speaker line"
        assert (
            client.post(url + "/decision", json={"status": "changes_requested"}).status_code == 422
        )
        with engine.begin() as conn:
            stamp = utcnow()
            conn.execute(
                render_tasks.insert().values(
                    id=uuid4(),
                    episode_id=episode_id,
                    status="queued",
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
        assert client.post(url + "/decision", json={"status": "approved"}).status_code == 409


def test_failure_can_retry_and_human_can_return_the_same_cut(engine):
    storage = MemoryStorage()
    episode_id, render_id = seed_render(engine, storage)
    final_review.submit(engine, render_id)

    class MockReviewer:
        def review(self, video, srt, duration, episode):
            return FinalReport(summary="需要人工复看", findings=[])

    with engine.begin() as conn:
        conn.execute(final_review.jobs.update().values(status="running"))
    worker = final_review.FinalReviewWorker(engine, storage, MockReviewer())
    assert not worker.run_once()
    assert final_review.get(engine, render_id).error_code == "REVIEW_INTERRUPTED"
    assert final_review.submit(engine, render_id).status == "queued"
    assert worker.run_once()
    decision = final_review.decide(
        engine, render_id, final_review.HumanDecision(status="changes_requested", note="缩短停顿")
    )
    assert decision.status == "changes_requested" and decision.reviewer_note == "缩短停顿"


def test_gemini_sends_video_and_records_usage_for_validated_retry():
    recorded = []
    report = {"summary": "需要复核", "findings": []}

    def mock(request):
        assert request.url.path == "/v1beta/models/gemini-test:generateContent"
        assert request.headers["x-goog-api-key"] == "synthetic-key"
        body = json.loads(request.content)
        assert body["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "video/mp4"
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        text = "invalid" if not recorded else json.dumps(report)
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": text}]}}],
                "usageMetadata": {"promptTokenCount": 315, "candidatesTokenCount": 42},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        reviewer = GeminiFinalReviewer(
            "https://example.test", "synthetic-key", "gemini-test", recorded.append, client
        )
        assert reviewer.review(b"video", "srt", 5, uuid4()).summary == "需要复核"
    assert [row["ok"] for row in recorded] == [False, True]
    assert recorded[1]["prompt_tokens"] == 315


def test_capcut_handoff_queues_the_rough_cut_before_review(engine):
    storage = MemoryStorage()
    episode_id, render_id = seed_render(engine, storage)
    with engine.begin() as conn:
        final_review.enqueue(conn, render_id, episode_id, editing=True)
    with pytest.raises(final_review.ReviewConflict):
        final_review.decide(engine, render_id, HumanDecision(status="approved"))
    (item,) = final_review.pending_capcut(engine)
    assert (item.render_task_id, item.width, item.height) == (render_id, 1920, 1080)
    saved = final_review.mark_capcut_imported(engine, render_id)
    assert saved.capcut_imported_at is not None
    assert final_review.mark_capcut_imported(engine, render_id) == saved
    assert final_review.pending_capcut(engine) == []
    assert final_review.submit(engine, render_id).status == "queued"


def test_capcut_export_becomes_an_immutable_new_ai_review(engine, monkeypatch):
    storage = MemoryStorage()
    episode_id, render_id = seed_render(engine, storage)
    with engine.begin() as conn:
        final_review.enqueue(conn, render_id, episode_id, editing=True)
    monkeypatch.setattr(final_review, "probe_export", lambda path: (1920, 1080, 29.97, 7.0))
    app = FastAPI()
    app.include_router(router)
    app.state.engine = engine
    app.state.storage = storage
    app.state.settings = SimpleNamespace(capcut_handoff_enabled=True, final_review_enabled=True)
    client = TestClient(app)
    route = f"/final-review/capcut/{render_id}/export"
    assert client.post(route, content=b"wrong").status_code == 415
    headers = {"Content-Type": "video/mp4"}
    response = client.post(route, content=b"edited video", headers=headers)
    assert response.status_code == 202, response.text
    job = response.json()
    assert job["status"] == "queued" and job["source_render_task_id"] == str(render_id)
    new_id = job["render_task_id"]
    assert new_id != str(render_id)
    assert client.get(f"/final-review/jobs/{new_id}/video").content == b"edited video"
    assert client.get(f"/final-review/jobs/{render_id}/video").content == b"test video"
    assert client.get(f"/final-review/jobs/{new_id}/subtitles").content == b""
    assert (
        client.post(route, content=b"edited video", headers=headers).json()["render_task_id"]
        == new_id
    )
    assert client.post(route, content=b"different clip", headers=headers).status_code == 409
    assert final_review.get(engine, render_id).status == "edited"


def test_dova_bgm_stores_official_track_provenance(engine):
    storage = MemoryStorage()
    episode_id, _ = seed_render(engine, storage)
    app = FastAPI()
    app.include_router(dova_router)
    app.state.engine = engine
    app.state.storage = storage
    client = TestClient(app)
    assert client.get("/bgm/catalog").json()["search_url"].startswith("https://opentracks.com/")
    url = f"/episodes/{episode_id}/dova-bgm"
    payload = {
        "source_url": "https://opentracks.com/bgm/detail/24110",
        "title": "Test",
        "composer": "Test composer",
        "format": "mp3",
        "data_base64": base64.b64encode(b"ID3sample").decode(),
    }
    assert (
        client.put(url, json={**payload, "source_url": "https://example.com/24110"}).status_code
        == 422
    )
    response = client.put(url, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["source_url"] == payload["source_url"]
    assert client.put(url, json=payload).json()["bgm_url"] == response.json()["bgm_url"]
