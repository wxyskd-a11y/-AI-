"""Tests for split-LLM (DeepSeek + Gemini), storyboard literal checks, and ChatGPT Plus CG flow."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from app.models.script import StoryboardOut
from app.models.tables import assets, characters, episodes, metadata, projects, shots, utcnow
from app.providers.image.png import make_png
from app.providers.llm.base import CompletionRaw, LLMExhaustedError, LLMProvider
from app.providers.llm.gemini import GeminiLLMProvider
from app.providers.storage.base import ObjectStorage
from app.routers.image import router as image_router
from app.routers.script import router as script_router
from app.routers.storyboard import router as storyboard_router
from app.services.storyboard_service import _storyboard_literal_checker


class _SimpleSchema(BaseModel):
    ok: bool
    line: str


class _MemoryStorage(ObjectStorage):
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}

    def put(self, key: str, data: bytes, content_type: str) -> str:
        self.objects[key] = (data, content_type)
        return f"s3://drama-assets/{key}"

    def read(self, key: str) -> bytes:
        return self.objects[key][0]

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)


class _RecordingProvider(LLMProvider):
    def __init__(self, tag: str, payload: dict) -> None:
        super().__init__()
        self.name = tag
        self.model = f"{tag}-model"
        self.payload = payload
        self.calls: list[str] = []

    def _complete(self, messages, *, temperature, max_tokens, purpose, timeout):
        del messages, temperature, max_tokens, timeout
        self.calls.append(purpose)
        return CompletionRaw(
            text=json.dumps(self.payload, ensure_ascii=False),
            usage={"prompt_tokens": 10, "completion_tokens": 20},
            http_status=200,
            latency_ms=5,
            request_payload={},
        )


def _sqlite_engine():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    metadata.create_all(engine)
    return engine


def _load_cg_watcher_module():
    script_path = Path(__file__).resolve().parents[3] / "scripts" / "cg_import_watcher.py"
    spec = importlib.util.spec_from_file_location("cg_import_watcher", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["cg_import_watcher"] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# 1. GeminiLLMProvider
# --------------------------------------------------------------------------- #


def test_gemini_llm_provider_strips_thoughts_and_tracks_usage():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content.decode("utf-8"))
        assert body["systemInstruction"]["parts"][0]["text"] == "system rule"
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"text": "internal thought", "thought": True},
                                {"text": '{"ok": true, "line": "观看一百遍mujica"}'},
                            ]
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 100,
                    "candidatesTokenCount": 40,
                    "thoughtsTokenCount": 60,
                    "cachedContentTokenCount": 20,
                },
            },
        )

    logs: list[dict] = []
    provider = GeminiLLMProvider(
        api_key="test-gemini-key",
        model="gemini-3.1-pro-preview",
        transport=httpx.MockTransport(handler),
        call_logger=logs.append,
    )
    result = provider.chat_json(
        "写一句台词",
        _SimpleSchema,
        system="system rule",
        purpose="episode",
    )

    assert len(seen) == 1
    assert seen[0].url.path.endswith("/v1beta/models/gemini-3.1-pro-preview:generateContent")
    assert seen[0].headers["x-goog-api-key"] == "test-gemini-key"
    assert result.data == _SimpleSchema(ok=True, line="观看一百遍mujica")
    assert result.usage.prompt_tokens == 100
    assert result.usage.completion_tokens == 100
    assert result.usage.reasoning_tokens == 60
    assert result.usage.cache_hit_tokens == 20
    assert result.usage.cost_cny > 0
    assert logs[0]["provider"] == "gemini"
    assert logs[0]["ok"] is True


def test_gemini_llm_provider_retries_503_and_stops_on_400():
    attempts = {"count": 0}

    def retry_handler(request: httpx.Request) -> httpx.Response:
        del request
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(503, text="temporarily unavailable")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": '{"ok": true, "line": "ok"}'}]}}
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
            },
        )

    provider = GeminiLLMProvider(
        api_key="test-key",
        transport=httpx.MockTransport(retry_handler),
    )
    res = provider.chat_json("hi", _SimpleSchema, max_retries=1)
    assert res.attempts == 2
    assert attempts["count"] == 2

    bad_provider = GeminiLLMProvider(
        api_key="test-key",
        transport=httpx.MockTransport(lambda _: httpx.Response(400, text="bad request")),
    )
    with pytest.raises(LLMExhaustedError) as exc_info:
        bad_provider.chat_json("hi", _SimpleSchema, max_retries=2)
    assert exc_info.value.attempts == 1


# --------------------------------------------------------------------------- #
# 2. Storyboard literal preservation & Split-LLM router dispatch
# --------------------------------------------------------------------------- #


def test_storyboard_literal_checker_enforces_verbatim_meme():
    sample = StoryboardOut.model_validate(
        {
            "shots": [
                {
                    "shot_no": 1,
                    "scene": "场景1 罗德岛办公室",
                    "shot_size": "medium",
                    "camera_move": "固定",
                    "visual_prompt": (
                        "阿米娅神情严肃看着博士，桌面放着平板，画面无文字，主体居中留白。"
                    ),
                    "dialogue": [
                        {"speaker": "阿米娅", "text": "罚你去看一百遍番剧！", "emotion": "严肃"}
                    ],
                    "narration": "",
                    "importance": "mid",
                    "render_mode": "still_motion",
                    "motion_preset": "static",
                    "tags": ["惩罚"],
                }
            ]
        }
    )
    checker = _storyboard_literal_checker(["观看一百遍mujica"], lambda _: None)
    with pytest.raises(ValueError, match="观看一百遍mujica"):
        checker(sample)

    sample.shots[0].dialogue[0].text = "罚你观看一百遍mujica！"
    checker(sample)


def test_split_llm_router_uses_stage_specific_providers():
    engine = _sqlite_engine()
    app = FastAPI()
    app.include_router(script_router)
    app.include_router(storyboard_router)
    outline_payload = {
        "drama_title": "罗德岛大刑",
        "logline": "博士犯错被判观看一百遍mujica的日常。",
        "characters": [
            {
                "name": "阿米娅",
                "role": "女主",
                "appearance_prompt": "棕发兔耳，黑色外套，蓝瞳",
                "personality": "认真温柔",
            },
            {
                "name": "博士",
                "role": "主角",
                "appearance_prompt": "深蓝连帽兜帽长外套与黑色战术面罩",
                "personality": "爱摸鱼",
            },
            {
                "name": "凯尔希",
                "role": "上司",
                "appearance_prompt": "白发绿瞳猫耳，披着白色医生大褂",
                "personality": "冷静毒舌",
            },
        ],
        "episodes": [
            {
                "episode_no": 1,
                "title": "上大刑",
                "summary": "博士又偷懒，被阿米娅和凯尔希判罚电子酷刑。",
                "end_hook": "平板突然自动循环播放。",
            }
        ],
    }
    episode_payload = {
        "episode_no": 1,
        "scenes": [
            {
                "scene_no": 1,
                "location": "罗德岛办公室",
                "time_of_day": "白天",
                "summary": "凯尔希抓包摸鱼博士并宣判电子酷刑。",
                "beats": [
                    {"type": "action", "text": "凯尔希把平板拍在桌上。"},
                    {
                        "type": "dialogue",
                        "speaker": "凯尔希",
                        "text": "罚你观看一百遍mujica。",
                        "emotion": "冷漠",
                    },
                    {
                        "type": "dialogue",
                        "speaker": "博士",
                        "text": "这比关禁闭还狠啊！",
                        "emotion": "崩溃",
                    },
                ],
            },
            {
                "scene_no": 2,
                "location": "走廊",
                "time_of_day": "黄昏",
                "summary": "博士看完后灵魂出窍，阿米娅递上热水。",
                "beats": [
                    {"type": "action", "text": "阿米娅端着热水走进走廊。"},
                    {
                        "type": "dialogue",
                        "speaker": "阿米娅",
                        "text": "博士，您还好吗？",
                        "emotion": "担心",
                    },
                ],
            },
        ],
    }
    ds_outline = _RecordingProvider("deepseek", outline_payload)
    gem_episode = _RecordingProvider("gemini", episode_payload)

    app.state.engine = engine
    app.state.provider = ds_outline
    app.state.outline_provider = ds_outline
    app.state.episode_provider = gem_episode
    app.state.storyboard_provider = ds_outline

    client = TestClient(app)
    r1 = client.post(
        "/script/outline",
        json={
            "genre": "明日方舟日常搞笑二创",
            "premise": "博士摸鱼被凯尔希上大刑",
            "episode_count": 1,
            "style_notes": "必须包含「观看一百遍mujica」",
        },
    )
    assert r1.status_code == 200, r1.text
    ep_id = r1.json()["episodes"][0]["episode_id"]
    assert ds_outline.calls == ["outline"]
    assert gem_episode.calls == []

    r2 = client.post("/script/episode", json={"episode_id": ep_id})
    assert r2.status_code == 200, r2.text
    assert gem_episode.calls == ["episode"]
    assert ds_outline.calls == ["outline"]


# --------------------------------------------------------------------------- #
# 3. ChatGPT Plus CG prompts + manual shot image upload
# --------------------------------------------------------------------------- #


def _seed_episode_for_cg(engine):
    stamp = utcnow()
    project_id = uuid4()
    episode_id = uuid4()
    char_id = uuid4()
    with engine.begin() as conn:
        conn.execute(
            projects.insert().values(
                id=project_id,
                title="罗德岛电子酷刑",
                genre="明日方舟二创",
                premise="博士被迫观看一百遍mujica",
                episode_count=1,
                aspect_ratio="16:9",
                target_duration_sec=180,
                content_mode="fan",
                render_style="puppet",
                output_resolution="1080p",
                script_format="skit",
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            characters.insert().values(
                id=char_id,
                project_id=project_id,
                name="阿米娅",
                role="女主",
                personality="认真",
                appearance_prompt="棕发兔耳、蓝色眼睛、深蓝外套",
                ref_image_url="s3://drama-assets/amiya.png",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="platform_sprite_import",
                url="s3://drama-assets/amiya.png",
                meta_json={
                    "character_id": str(char_id),
                    "character_name": "阿米娅",
                    "source_url": "https://media.prts.wiki/amiya.png",
                },
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            episodes.insert().values(
                id=episode_id,
                project_id=project_id,
                episode_no=1,
                title="第一集",
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            shots.insert(),
            [
                {
                    "id": uuid4(),
                    "episode_id": episode_id,
                    "shot_no": 1,
                    "scene": "场景1 办公室",
                    "shot_size": "medium",
                    "camera_move": "固定",
                    "visual_prompt": "阿米娅站在办公桌前。",
                    "dialogue_json": [{"speaker": "阿米娅", "text": "博士！", "emotion": "严肃"}],
                    "importance": "mid",
                    "render_mode": "still_motion",
                    "motion_preset": "static",
                    "status": "pending",
                    "retry_count": 0,
                    "shot_type": "puppet",
                    "created_at": stamp,
                    "updated_at": stamp,
                },
                {
                    "id": uuid4(),
                    "episode_id": episode_id,
                    "shot_no": 5,
                    "scene": "场景2 审判室",
                    "shot_size": "close_up",
                    "camera_move": "缓慢推进",
                    "visual_prompt": "高潮特写，阿米娅背后浮现压迫感红光，举起平板宣判电子酷刑。",
                    "dialogue_json": [
                        {"speaker": "阿米娅", "text": "罚你观看一百遍mujica！", "emotion": "威严"}
                    ],
                    "importance": "high",
                    "render_mode": "still_motion",
                    "motion_preset": "push_in",
                    "status": "audio_done",
                    "retry_count": 0,
                    "shot_type": "full_image",
                    "created_at": stamp,
                    "updated_at": stamp,
                },
            ],
        )
    return project_id, episode_id


def test_cg_prompts_and_manual_shot_image_upload():
    engine = _sqlite_engine()
    storage = _MemoryStorage()
    project_id, episode_id = _seed_episode_for_cg(engine)

    app = FastAPI()
    app.include_router(image_router)
    app.state.engine = engine
    app.state.storage = storage
    client = TestClient(app)

    r_prompts = client.get(f"/episodes/{episode_id}/cg-prompts")
    assert r_prompts.status_code == 200, r_prompts.text
    body = r_prompts.json()
    assert body["cg_shot_count"] == 1
    assert body["completed_cg_count"] == 0
    assert body["total_shots"] == 2
    shot_item = body["shots"][0]
    assert shot_item["shot_no"] == 5
    assert shot_item["suggested_filename"] == "shot_05.png"
    assert "横屏 16:9" in shot_item["chatgpt_prompt"]
    assert "禁止 Q 版" in shot_item["chatgpt_prompt"]
    assert shot_item["ref_characters"][0]["source_url"] == "https://media.prts.wiki/amiya.png"

    png_bytes = make_png(320, 180, "cg-shot-5")
    r_upload = client.put(
        f"/episodes/{episode_id}/shots/5/image",
        json={
            "image_base64": base64.b64encode(png_bytes).decode("ascii"),
            "content_type": "image/png",
            "source": "chatgpt_plus",
        },
    )
    assert r_upload.status_code == 200, r_upload.text
    up = r_upload.json()
    assert up["shot_no"] == 5
    assert up["width"] == 320
    assert up["height"] == 180
    assert up["source"] == "chatgpt_plus"
    assert up["status"] == "image_done"
    assert up["image_url"].endswith("shot_005.png")

    r_after = client.get(f"/episodes/{episode_id}/cg-prompts")
    assert r_after.json()["completed_cg_count"] == 1
    assert r_after.json()["shots"][0]["has_image"] is True

    with engine.connect() as conn:
        asset_row = conn.execute(
            select(assets).where(assets.c.project_id == project_id, assets.c.kind == "shot_image")
        ).mappings().one()
        assert asset_row["meta_json"]["source"] == "chatgpt_plus"


# --------------------------------------------------------------------------- #
# 4. scripts/cg_import_watcher.py
# --------------------------------------------------------------------------- #


def test_cg_import_watcher_parse_and_scan_once(tmp_path: Path):
    watcher = _load_cg_watcher_module()
    assert watcher.parse_shot_no("shot_05.png") == 5
    assert watcher.parse_shot_no("shot-12_final.jpg") == 12
    assert watcher.parse_shot_no("05.webp") == 5
    assert watcher.parse_shot_no("第8镜.png") == 8
    assert watcher.parse_shot_no("notes.md") is None

    class _FakeAPI:
        def __init__(self) -> None:
            self.uploads: list[tuple[str, int, str]] = []

        def get_cg_prompts(self, episode_id: str, *, include_all: bool = False) -> dict:
            del include_all
            return {
                "episode_id": episode_id,
                "drama_title": "测试剧",
                "episode_no": 1,
                "aspect_ratio": "16:9",
                "output_resolution": "1080p",
                "cg_shot_count": 1,
                "completed_cg_count": 0,
                "shots": [
                    {
                        "shot_no": 5,
                        "scene": "审判室",
                        "shot_size": "close_up",
                        "importance": "high",
                        "has_image": False,
                        "suggested_filename": "shot_05.png",
                        "chatgpt_prompt": "请绘制一张 16:9 CG",
                        "ref_characters": [],
                    }
                ],
            }

        def upload_shot_image(self, episode_id, shot_no, data, *, content_type, source):
            del data
            self.uploads.append((episode_id, shot_no, f"{content_type}:{source}"))
            return {
                "episode_id": episode_id,
                "shot_no": shot_no,
                "width": 160,
                "height": 90,
                "image_url": f"s3://drama-assets/shot_{shot_no:03d}.png",
            }

    api = _FakeAPI()
    ep_id = str(uuid4())
    _, sheet = watcher.export_prompt_sheet(api, ep_id, tmp_path)
    assert sheet.exists()
    assert "shot_05.png" in sheet.read_text(encoding="utf-8")

    cg_file = tmp_path / "shot_05.png"
    cg_file.write_bytes(make_png(160, 90, "watcher-shot-5"))

    state = {"uploaded": {}}
    seen_stats: dict = {}
    # First call records size/mtime while settling
    res1 = watcher.scan_once(
        api,
        ep_id,
        tmp_path,
        state,
        allowed_shots={5},
        seen_stats=seen_stats,
        settle_seconds=1.0,
        source="chatgpt_plus",
        now=100.0,
    )
    assert res1 == []

    # Second call after settle_seconds uploads once
    res2 = watcher.scan_once(
        api,
        ep_id,
        tmp_path,
        state,
        allowed_shots={5},
        seen_stats=seen_stats,
        settle_seconds=1.0,
        source="chatgpt_plus",
        now=102.0,
    )
    assert len(res2) == 1
    assert api.uploads == [(ep_id, 5, "image/png:chatgpt_plus")]

    # Third call with unchanged bytes is deduplicated by SHA-256
    res3 = watcher.scan_once(
        api,
        ep_id,
        tmp_path,
        state,
        allowed_shots={5},
        seen_stats=seen_stats,
        settle_seconds=1.0,
        source="chatgpt_plus",
        now=105.0,
    )
    assert res3 == []
