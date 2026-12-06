"""Tests for PRTS Wiki asset import, hybrid puppet+key-shot M3 skipping, and Arknights workflow."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from app.models.tables import assets, characters, episodes, projects, shots, sprite_tasks, utcnow
from app.providers.asset_source import AssetSourceError, PRTSAssetProvider
from app.providers.image.base import ImageResult
from app.providers.storage.memory import MemoryStorage
from app.routers.asset_import import router as asset_import_router
from app.services import image_service, puppet_assets, script_service


def make_png(size: tuple[int, int] = (64, 64), rgba=(120, 180, 240, 255)) -> bytes:
    buf = BytesIO()
    img = Image.new("RGBA", size, rgba)
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_mock_prts_provider() -> PRTSAssetProvider:
    sprite_png = make_png((128, 128), (200, 120, 140, 255))
    bg_png = make_png((320, 180), (40, 60, 90, 255))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "prts.wiki" and request.url.path == "/api.php":
            params = dict(request.url.params)
            if params.get("titles") == "File:立绘_阿米娅_1.png":
                return httpx.Response(
                    200,
                    json={
                        "query": {
                            "pages": {
                                "2006": {
                                    "title": "文件:立绘 阿米娅 1.png",
                                    "imageinfo": [
                                        {
                                            "url": "https://media.prts.wiki/d/dd/Amiya_1.png",
                                            "descriptionurl": "https://prts.wiki/w/文件:立绘_阿米娅_1.png",
                                            "width": 128,
                                            "height": 128,
                                        }
                                    ],
                                }
                            }
                        }
                    },
                )
            if params.get("titles") == "File:立绘_阿米娅_2.png":
                return httpx.Response(200, json={"query": {"pages": {"-1": {"missing": ""}}}})
            if params.get("list") == "allimages":
                prefix = params.get("aiprefix", "")
                if prefix.startswith("Avg_bg"):
                    return httpx.Response(
                        200,
                        json={
                            "query": {
                                "allimages": [
                                    {
                                        "name": "Avg_bg_rhodes_office.png",
                                        "title": "文件:Avg bg rhodes office.png",
                                        "url": "https://media.prts.wiki/4/4f/Avg_bg_rhodes_office.png",
                                        "descriptionurl": "https://prts.wiki/w/文件:Avg_bg_rhodes_office.png",
                                        "width": 320,
                                        "height": 180,
                                    }
                                ]
                            }
                        },
                    )
                if prefix.startswith("立绘_"):
                    return httpx.Response(
                        200,
                        json={
                            "query": {
                                "allimages": [
                                    {
                                        "name": "立绘_阿米娅_1.png",
                                        "title": "文件:立绘 阿米娅 1.png",
                                        "url": "https://media.prts.wiki/d/dd/Amiya_1.png",
                                        "width": 128,
                                        "height": 128,
                                    }
                                ]
                            }
                        },
                    )
            return httpx.Response(200, json={"query": {"pages": {"-1": {"missing": ""}}}})
        if request.url.host == "media.prts.wiki":
            if "Amiya_1.png" in request.url.path:
                return httpx.Response(200, content=sprite_png)
            if "Avg_bg_rhodes_office.png" in request.url.path:
                return httpx.Response(200, content=bg_png)
            return httpx.Response(404)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return PRTSAssetProvider(client=client)


def seed_fan_project(engine):
    project_id, episode_id, char_id = uuid4(), uuid4(), uuid4()
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(
            projects.insert().values(
                id=project_id,
                title="罗德岛摸鱼日常",
                genre="明日方舟二创",
                content_mode="fan",
                render_style="full_image",
                aspect_ratio="16:9",
                output_resolution="1080p",
                script_format="skit",
                status="storyboarded",
                created_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            characters.insert().values(
                id=char_id,
                project_id=project_id,
                name="阿米娅",
                role="吐槽役",
                appearance_prompt="棕色长发兔耳",
                personality="认真温柔",
                created_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            episodes.insert().values(
                id=episode_id,
                project_id=project_id,
                episode_no=1,
                title="第1集 博士不见了",
                status="storyboarded",
                created_at=now,
                updated_at=now,
            )
        )
    return project_id, episode_id, char_id


def test_prts_provider_rejects_external_host_and_falls_back_from_e2():
    provider = make_mock_prts_provider()
    with pytest.raises(AssetSourceError) as exc_info:
        provider.fetch_character_sprite("阿米娅", url="https://evil.example.com/a.png")
    assert exc_info.value.code == "INVALID_ASSET_URL"

    # E2 missing in mock -> gracefully falls back to E0 (_1.png)
    fetched = provider.fetch_character_sprite("阿米娅", stage="e2")
    assert fetched.source == "prts"
    assert fetched.width == 128 and fetched.height == 128
    assert fetched.source_url == "https://media.prts.wiki/d/dd/Amiya_1.png"


def test_prts_batch_import_binds_ref_sprite_bg_and_queues_ai_expansion(engine):
    project_id, _, char_id = seed_fan_project(engine)
    storage = MemoryStorage()
    provider = make_mock_prts_provider()

    app = FastAPI()
    app.include_router(asset_import_router)
    app.state.engine = engine
    app.state.storage = storage
    app.state.asset_sources = {"prts": provider}

    with TestClient(app) as client:
        search = client.get("/assets/sources/prts/search", params={"kind": "background"})
        assert search.status_code == 200
        assert search.json()["items"][0]["url"].endswith("Avg_bg_rhodes_office.png")

        resp = client.post(
            f"/projects/{project_id}/import-assets",
            json={
                "source": "prts",
                "auto_expand_sprites": True,
                "characters": [
                    {
                        "character_name": "阿米娅",
                        "operator_name": "阿米娅",
                        "stage": "e0",
                        "subtitle_color": "#66CCFF",
                    }
                ],
                "backgrounds": [
                    {
                        "key": "罗德岛办公室",
                        "query": "rhodes_office",
                    }
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert len(data["characters"]) == 1
        assert len(data["backgrounds"]) == 1
        assert len(data["expansion_task_ids"]) == 1
        assert data["characters"][0]["source_url"] == "https://media.prts.wiki/d/dd/Amiya_1.png"
        assert (
            data["backgrounds"][0]["source_url"]
            == "https://media.prts.wiki/4/4f/Avg_bg_rhodes_office.png"
        )

    sprites = puppet_assets.list_character_sprites(engine, char_id)
    assert len(sprites) == 1 and sprites[0].expression.value == "neutral"
    bgs = puppet_assets.list_scene_backgrounds(engine, project_id)
    assert len(bgs) == 1 and bgs[0].key == "罗德岛办公室"

    with engine.connect() as conn:
        proj = conn.execute(select(projects).where(projects.c.id == project_id)).mappings().one()
        assert proj["render_style"] == "puppet"
        char_row = (
            conn.execute(select(characters).where(characters.c.id == char_id)).mappings().one()
        )
        assert char_row["ref_image_url"] is not None
        assert char_row["subtitle_color"] == "#66CCFF"
        task_rows = conn.execute(select(sprite_tasks)).mappings().all()
        assert len(task_rows) == 1 and task_rows[0]["status"] == "queued"
        provenance = (
            conn.execute(
                select(assets.c.kind, assets.c.meta_json).where(assets.c.project_id == project_id)
            )
            .mappings()
            .all()
        )
        kinds = {row["kind"] for row in provenance}
        assert "platform_sprite_import" in kinds
        assert "platform_background_import" in kinds


def test_hybrid_mode_m3_skips_puppet_shots_and_generates_key_full_image_shots(engine):
    project_id, episode_id, _ = seed_fan_project(engine)
    storage = MemoryStorage()
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(
            shots.insert(),
            [
                {
                    "id": uuid4(),
                    "episode_id": episode_id,
                    "shot_no": 1,
                    "scene": "罗德岛办公室",
                    "shot_size": "medium",
                    "camera_move": "固定",
                    "visual_prompt": "阿米娅站在办公室前说话，分层立绘镜头",
                    "dialogue_json": [{"speaker": "阿米娅", "text": "博士！", "emotion": "开心"}],
                    "importance": "mid",
                    "render_mode": "still_motion",
                    "motion_preset": "static",
                    "status": "pending",
                    "retry_count": 0,
                    "tags": [],
                    "shot_type": "puppet",
                    "background_key": "罗德岛办公室",
                    "layers_json": [],
                    "created_at": now,
                    "updated_at": now,
                },
                {
                    "id": uuid4(),
                    "episode_id": episode_id,
                    "shot_no": 2,
                    "scene": "罗德岛办公室",
                    "shot_size": "close_up",
                    "camera_move": "推进",
                    "visual_prompt": "高潮特写，博士从文件堆里探出头，光影戏剧化",
                    "dialogue_json": [
                        {"speaker": "阿米娅", "text": "工作还没完！", "emotion": "生气"}
                    ],
                    "importance": "high",
                    "render_mode": "still_motion",
                    "motion_preset": "push_in",
                    "status": "pending",
                    "retry_count": 0,
                    "tags": [],
                    "shot_type": "full_image",
                    "background_key": "罗德岛办公室",
                    "layers_json": [],
                    "created_at": now,
                    "updated_at": now,
                },
            ],
        )

    calls: list[str] = []

    class FakeImageProvider:
        name = "fake-gemini"
        model = "gemini-image-test"

        def generate(self, request):
            calls.append(request.prompt)
            return ImageResult(
                data=make_png((160, 90)),
                content_type="image/png",
                width=160,
                height=90,
                model=self.model,
                cost_usd=0.04,
            )

    outcome = image_service.generate_episode_images(
        engine,
        FakeImageProvider(),
        storage,
        episode_id,
        call_logger=lambda _: None,
    )
    assert len(calls) == 1
    by_no = {item.shot_no: item for item in outcome.shots}
    assert by_no[1].source == "skipped_puppet"
    assert by_no[2].source == "generated"
    assert outcome.cost_usd == 0.04
    assert any("混合模式已跳过分层立绘镜头" in w for w in outcome.warnings)


def test_arknights_fan_guidance_and_workflow_graph():
    from app.models.script import Beat, EpisodeScript, Scene
    from app.project_config import DEFAULT_DURATION_SEC, scene_count_range, shot_count_range
    from app.rules import validate_script

    assert DEFAULT_DURATION_SEC == 180
    assert shot_count_range(180) == (30, 45)
    assert scene_count_range(180) == (4, 7)
    assert scene_count_range(60) == (2, 4)

    assert "明日方舟" in script_service._with_fan_guidance("fan", None)
    assert script_service._with_fan_guidance("original", None) == "（无）"

    # Literal meme enforcement extracted from 「」 in style_notes
    literals = script_service._required_literals("台词必须原样出现「刷了100遍mujica」")
    assert literals == ["刷了100遍mujica"]
    checker = script_service._literal_checker(literals, validate_script)
    bad_script = EpisodeScript(
        episode_no=1,
        scenes=[
            Scene(
                scene_no=1,
                location="影音室",
                summary="测试场次一，足够八个字以上",
                beats=[
                    Beat(type="action", text="莫菲丝堵在门口"),
                    Beat(type="dialogue", speaker="莫菲丝", text="看了一百遍", emotion="得意"),
                ],
            ),
            Scene(
                scene_no=2,
                location="影音室",
                summary="测试场次二，足够八个字以上",
                beats=[
                    Beat(type="action", text="博士叹了口气"),
                    Beat(type="dialogue", speaker="博士", text="我要出门", emotion="平静"),
                ],
            ),
        ],
    )
    with pytest.raises(ValueError, match="刷了100遍mujica"):
        checker(bad_script)

    workflow_path = (
        Path(__file__).resolve().parents[3] / "workflows" / "arknights-fan-episode.json"
    )
    workflow = json.loads(workflow_path.read_text(encoding="utf-8"))
    validator_node = next(n for n in workflow["nodes"] if n["name"] == "校验与默认配置")
    assert "target_duration_sec ?? 180" in validator_node["parameters"]["jsCode"]
    node_names = {node["name"] for node in workflow["nodes"]}
    assert "读取梗库" in node_names and "注入热梗" in node_names
    for src, outputs in workflow["connections"].items():
        assert src in node_names
        for branches in outputs.get("main", []):
            for edge in branches:
                assert edge["node"] in node_names
