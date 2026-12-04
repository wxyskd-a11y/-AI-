"""Unit and HTTP tests for M6 hard-rule reviews (script / images / final) and manual approvals."""

from __future__ import annotations

import json
import struct
import subprocess
import zlib
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import update

from app.database import make_call_logger
from app.main import create_app
from app.models.script import OutlineRequest
from app.models.tables import assets, episodes, shots, utcnow
from app.providers.image.mock import MockImageProvider
from app.providers.image.png import PNG_SIGNATURE, make_png
from app.providers.storage.memory import MemoryStorage
from app.services import image_service, review_service, script_service, storyboard_service
from app.services.review_service import ReviewError


def _solid_black_png(width: int, height: int) -> bytes:
    def chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = (b"\x00" + b"\x00\x00\x00" * width) * height
    return (
        PNG_SIGNATURE
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _seed_episode(
    engine,
    provider_factory,
    *,
    content_mode: str = "fan",
    style_notes: str = "二次元冷调科幻画风",
    aspect_ratio: str = "16:9",
):
    provider = provider_factory("outline_ok", "episode_ok", "storyboard_ok")
    outline = script_service.create_outline(
        engine,
        provider,
        OutlineRequest(
            genre="科幻二创",
            premise="废墟夜雨中的护送行动遭遇伏击",
            episode_count=3,
            style_notes=style_notes,
            aspect_ratio=aspect_ratio,
            target_duration_sec=72,
            content_mode=content_mode,
        ),
    )
    ep_id = outline.episode_ids[1]
    script_service.generate_episode_script(engine, provider, ep_id)
    storyboard_service.split_storyboard(engine, provider, ep_id)
    return outline.project_id, ep_id


def test_script_review_compliance_speaker_and_budget_gate(engine, provider_factory):
    project_id, ep_id = _seed_episode(engine, provider_factory, style_notes="")
    storage = MemoryStorage()

    # 1. Clean run with mock image cost -> warn (fan mode empty style_notes), pending manual gate.
    rev = review_service.run_review(
        engine,
        storage,
        ep_id,
        "script",
        require_manual_approval=True,
        budget_limit_usd=10.0,
        image_provider="mock",
    )
    assert rev.auto_status == "warn"
    assert rev.decision == "pending"
    assert any(i.code == "FAN_STYLE_NOTES_EMPTY" for i in rev.issues)

    # 2. Tight budget triggers BUDGET_EXCEEDED error.
    over_budget = review_service.run_review(
        engine,
        storage,
        ep_id,
        "script",
        budget_limit_usd=0.20,
        image_provider="gemini",
        unit_image_cost_usd=0.05,
    )
    assert over_budget.auto_status == "fail"
    assert any(i.code == "BUDGET_EXCEEDED" for i in over_budget.issues)

    # 3. Custom blocked term & unknown speaker trigger errors + flagged_shots.
    shot_rows = storyboard_service.list_shots(engine, ep_id)
    with engine.begin() as conn:
        conn.execute(
            update(shots)
            .where(shots.c.id == shot_rows[0]["id"])
            .values(
                visual_prompt="中景，违禁词测试画面，包含字幕和招牌写着大字",
                dialogue_json=[{"speaker": "路人甲不在名单", "text": "测试", "emotion": "平静"}],
            )
        )
    flagged_rev = review_service.run_review(
        engine,
        storage,
        ep_id,
        "script",
        blocked_terms=["违禁词测试"],
        budget_limit_usd=10.0,
    )
    codes = {i.code for i in flagged_rev.issues}
    assert {"COMPLIANCE_BLOCKED", "UNKNOWN_SPEAKER", "VISUAL_PROMPT_TEXT_RISK"} <= codes
    assert shot_rows[0]["shot_no"] in flagged_rev.flagged_shots


def test_images_review_detects_missing_ratio_and_solid_black(engine, provider_factory):
    project_id, ep_id = _seed_episode(engine, provider_factory)
    storage = MemoryStorage()
    call_logger = make_call_logger(engine)
    provider = MockImageProvider()

    # Before images exist -> fail with IMAGE_MISSING.
    missing_rev = review_service.run_review(engine, storage, ep_id, "images")
    assert missing_rev.auto_status == "fail"
    assert len(missing_rev.flagged_shots) > 0

    # Generate all refs + shots -> pass cleanly.
    image_service.generate_character_refs(
        engine, provider, storage, project_id, call_logger, sleep_fn=lambda _: None
    )
    image_service.generate_episode_images(
        engine, provider, storage, ep_id, call_logger, sleep_fn=lambda _: None
    )
    ok_rev = review_service.run_review(
        engine, storage, ep_id, "images", require_manual_approval=False
    )
    assert ok_rev.auto_status == "pass"
    assert ok_rev.decision == "approved"
    assert ok_rev.flagged_shots == []

    # Corrupt shot 1 with wrong aspect ratio (9:16 in a 16:9 project) and shot 2 with solid black.
    shot_rows = storyboard_service.list_shots(engine, ep_id)
    key1 = shot_rows[0]["image_url"].split(f"s3://{storage.bucket}/", 1)[1]
    key2 = shot_rows[1]["image_url"].split(f"s3://{storage.bucket}/", 1)[1]
    storage.put(key1, make_png(180, 320, "wrong-ratio"), "image/png")
    storage.put(key2, _solid_black_png(320, 180), "image/png")

    bad_rev = review_service.run_review(engine, storage, ep_id, "images")
    assert bad_rev.auto_status == "fail"
    codes = {(i.shot_no, i.code) for i in bad_rev.issues}
    assert (shot_rows[0]["shot_no"], "ASPECT_RATIO_MISMATCH") in codes
    assert (shot_rows[1]["shot_no"], "IMAGE_SOLID_COLOR") in codes
    assert bad_rev.flagged_shots == [shot_rows[0]["shot_no"], shot_rows[1]["shot_no"]]


def test_final_review_srt_overlap_ffprobe_and_episode_approval(
    engine, provider_factory, monkeypatch
):
    project_id, ep_id = _seed_episode(engine, provider_factory)
    storage = MemoryStorage()

    # Missing final assets -> fail.
    miss = review_service.run_review(engine, storage, ep_id, "final")
    assert miss.auto_status == "fail"
    assert {i.code for i in miss.issues} >= {"FINAL_VIDEO_MISSING", "FINAL_SUBTITLE_MISSING"}

    # Store fake MP4 header + overlapping SRT.
    mp4_url = storage.put(
        "projects/p/ep1/final.mp4", b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64, "video/mp4"
    )
    bad_srt = (
        "1\n00:00:00,000 --> 00:00:03,000\n第一句\n\n"
        "2\n00:00:02,000 --> 00:00:04,500\n重叠的第二句\n"
    )
    srt_url = storage.put("projects/p/ep1/final.srt", bad_srt.encode("utf-8"), "text/plain")
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(
            assets.insert().values(
                [
                    {
                        "id": uuid4(),
                        "project_id": project_id,
                        "kind": "episode_video",
                        "url": mp4_url,
                        "meta_json": {"episode_id": str(ep_id)},
                        "created_at": now,
                        "updated_at": now,
                    },
                    {
                        "id": uuid4(),
                        "project_id": project_id,
                        "kind": "episode_subtitle",
                        "url": srt_url,
                        "meta_json": {"episode_id": str(ep_id)},
                        "created_at": now,
                        "updated_at": now,
                    },
                ]
            )
        )

    probe_json = json.dumps(
        {
            "format": {"duration": "12.5"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720},
                {"codec_type": "audio", "codec_name": "aac"},
            ],
        }
    ).encode("utf-8")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess(["ffprobe"], 0, probe_json, b""),
    )

    overlap_rev = review_service.run_review(engine, storage, ep_id, "final")
    assert overlap_rev.auto_status == "fail"
    assert any(i.code == "SUBTITLE_OVERLAP" for i in overlap_rev.issues)

    # Cannot approve a failed review without force=True + reviewer_note.
    try:
        review_service.decide_review(engine, overlap_rev.review_id, decision="approved")
    except ReviewError as exc:
        assert exc.code == "REVIEW_FAILED_CANNOT_APPROVE"
    else:
        raise AssertionError("expected REVIEW_FAILED_CANNOT_APPROVE")

    try:
        review_service.decide_review(engine, overlap_rev.review_id, decision="approved", force=True)
    except ReviewError as exc:
        assert exc.code == "REVIEW_NOTE_REQUIRED"
    else:
        raise AssertionError("expected REVIEW_NOTE_REQUIRED")

    # Replace with clean SRT -> passes and manual approval advances episode status to approved.
    good_srt = (
        "1\n00:00:00,000 --> 00:00:02,500\n第一句\n\n2\n00:00:02,750 --> 00:00:05,000\n第二句\n"
    )
    storage.put("projects/p/ep1/final.srt", good_srt.encode("utf-8"), "text/plain")
    clean_rev = review_service.run_review(engine, storage, ep_id, "final")
    assert clean_rev.auto_status == "pass"
    assert len(clean_rev.metrics["publish_checklist"]) >= 3

    approved = review_service.decide_review(
        engine, clean_rev.review_id, decision="approved", reviewer_note="审核通过"
    )
    assert approved.decision == "approved"
    assert script_service.get_episode(engine, ep_id)["status"] == "approved"


def test_review_http_endpoints(engine, provider_factory, configured_env, monkeypatch):
    storage = MemoryStorage()
    monkeypatch.setattr("app.main.initialize_database", lambda _settings: None)
    monkeypatch.setattr("app.main.create_engine_for", lambda _settings: engine)
    monkeypatch.setattr("app.main.S3Storage", lambda **_kwargs: storage)
    monkeypatch.setattr(engine, "dispose", lambda: None)

    _, ep_id = _seed_episode(engine, provider_factory)

    app = create_app()
    with TestClient(app) as client:
        run_resp = client.post(
            "/review/run",
            json={"episode_id": str(ep_id), "stage": "script", "require_manual_approval": True},
        )
        assert run_resp.status_code == 200, run_resp.text
        rev_id = run_resp.json()["review_id"]
        assert run_resp.json()["decision"] == "pending"

        dec_resp = client.post(
            f"/review/{rev_id}/decision",
            json={
                "decision": "rejected",
                "reviewer_note": "第 2 镜节奏偏慢，需重写",
                "flagged_shots": [2],
            },
        )
        assert dec_resp.status_code == 200
        assert dec_resp.json()["decision"] == "rejected"
        assert dec_resp.json()["flagged_shots"] == [2]

        single = client.get(f"/review/{rev_id}")
        assert single.status_code == 200
        assert single.json()["reviewer_note"] == "第 2 镜节奏偏慢，需重写"

        listing = client.get(f"/episodes/{ep_id}/reviews?stage=script")
        assert listing.status_code == 200
        assert listing.json()["latest_by_stage"]["script"]["review_id"] == rev_id

        assert client.get(f"/review/{uuid4()}").status_code == 404
        # Ensure episodes table row is still intact for non-final rejection
        with engine.connect() as conn:
            ep_status = (
                conn.execute(episodes.select().where(episodes.c.id == ep_id))
                .mappings()
                .one()["status"]
            )
        assert ep_status != "rejected"
