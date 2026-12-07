"""Tests for M9 puppet props layer, procedural manga FX, extended overlays, and local library."""

from __future__ import annotations

import base64
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.models.script import Beat, CharacterLayer, PropLayer, Shot
from app.models.tables import characters, episodes, metadata, projects, shots, utcnow
from app.providers.image.png import make_png
from app.providers.storage.base import ObjectStorage
from app.routers.puppet import router as puppet_router
from app.routers.script import router as script_router
from app.routers.storyboard import router as storyboard_router
from app.services import compositor, fx_library
from app.services.compositor import PropLayerSpec, PuppetLayerSpec, PuppetShotSpec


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


def _sqlite_engine():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    metadata.create_all(engine)
    return engine


def test_shot_and_layer_normalize_chinese_fx_overlay_and_props():
    layer = CharacterLayer(character="莫菲丝", fx=["社死", "冷汗", "sparkle"])
    assert layer.fx == ["gloom", "sweat", "sparkle"]

    prop = PropLayer(key="墨镜", target="莫菲丝", slot="眼睛", enter="掉落", z_order="前")
    assert prop.slot == "eyes"
    assert prop.enter == "drop"
    assert prop.z_order == "front"

    shot = Shot.model_validate(
        {
            "shot_no": 1,
            "scene": "场景1 演习场",
            "shot_size": "medium",
            "camera_move": "固定",
            "visual_prompt": "莫菲丝戴上墨镜摆出优雅姿势，背景演习场炮火余烟袅袅。",
            "overlay": "集中线",
            "layers": [layer.model_dump()],
            "props": [prop.model_dump()],
        }
    )
    assert shot.overlay == "speed_lines"
    assert shot.props[0].key == "墨镜"

    custom_shot = Shot.model_validate(
        {
            "shot_no": 2,
            "scene": "场景1 演习场",
            "shot_size": "medium",
            "camera_move": "固定",
            "visual_prompt": "莫菲丝触发自定义粒子光效，四周浮现星辉与半透明边框。",
            "overlay": "my_custom_aura",
        }
    )
    assert custom_shot.overlay == "my_custom_aura"


def test_compositor_renders_all_builtin_overlays_char_fx_and_props(tmp_path: Path):
    bg_bytes = make_png(320, 180, "bg-rhodes")
    sprite_bytes = make_png(120, 220, "sprite-morpheus")
    # Put a custom FX PNG into local library folder
    fx_dir = tmp_path / "fx"
    fx_dir.mkdir(parents=True)
    (fx_dir / "custom_border.png").write_bytes(make_png(64, 64, "custom-fx"))
    props_dir = tmp_path / "props"
    props_dir.mkdir(parents=True)
    (props_dir / "custom_card.png").write_bytes(make_png(64, 64, "custom-prop"))

    assets_map = {
        "s3://b/bg.png": bg_bytes,
        "s3://b/morpheus.png": sprite_bytes,
    }

    for overlay in (
        "halftone",
        "speed_lines",
        "spotlight",
        "grayscale",
        "vignette",
        "impact_red",
        "custom_border",
    ):
        spec = PuppetShotSpec(
            background_url="s3://b/bg.png",
            layers=(
                PuppetLayerSpec(
                    character="莫菲丝",
                    position="center",
                    view="front",
                    default_expression="neutral",
                    scale=1.0,
                    enter="none",
                    flip=False,
                    sprites={("neutral", "base"): "s3://b/morpheus.png"},
                    steady=True,
                    fx=("anger", "sweat", "shock", "sparkle", "gloom", "question", "heart"),
                ),
            ),
            cues=(),
            overlay=overlay,
            props=(
                PropLayerSpec(key="墨镜", target="莫菲丝", slot="eyes", enter="drop"),
                PropLayerSpec(key="卡尔顿", target="莫菲丝", slot="side_left", z_order="back"),
                PropLayerSpec(key="custom_card", target=None, slot="foreground", enter="pop"),
            ),
            library_dir=str(tmp_path),
        )
        frames = compositor.composite_frames(spec, 3, 320, 180, 12, assets_map.__getitem__)
        assert len(frames) == 3
        assert frames[0].size == (320, 180)


def test_prop_fx_upload_and_library_endpoints(tmp_path: Path):
    engine = _sqlite_engine()
    storage = _MemoryStorage()
    project_id = uuid4()
    episode_id = uuid4()
    stamp = utcnow()
    with engine.begin() as conn:
        conn.execute(
            projects.insert().values(
                id=project_id,
                title="道具测试",
                genre="二创",
                premise="测试道具和特效",
                episode_count=1,
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            episodes.insert().values(
                id=episode_id,
                project_id=project_id,
                episode_no=1,
                title="第1集",
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            shots.insert().values(
                id=uuid4(),
                episode_id=episode_id,
                shot_no=1,
                scene="演习场",
                shot_size="medium",
                camera_move="固定",
                visual_prompt="测试道具特效叠加与角色分层排布画面，演习场阳光明媚无文字。",
                dialogue_json=[],
                importance="mid",
                render_mode="still_motion",
                motion_preset="static",
                status="pending",
                retry_count=0,
                shot_type="puppet",
                created_at=stamp,
                updated_at=stamp,
            )
        )

    (tmp_path / "props").mkdir(parents=True)
    (tmp_path / "fx").mkdir(parents=True)
    (tmp_path / "props" / "苹果派.png").write_bytes(make_png(64, 64, "pie"))
    (tmp_path / "fx" / "红光闪.png").write_bytes(make_png(64, 64, "red"))

    app = FastAPI()
    app.include_router(puppet_router)
    app.state.engine = engine
    app.state.storage = storage
    app.state.settings = type("S", (), {"asset_library_dir": str(tmp_path)})()
    client = TestClient(app)

    r_lib = client.get("/library/assets")
    assert r_lib.status_code == 200
    lib = r_lib.json()
    assert "speed_lines" in lib["builtin_overlays"]
    assert "gloom" in lib["builtin_char_fx"]
    assert "苹果派" in lib["local_props"]
    assert "红光闪" in lib["local_fx"]

    img_b64 = base64.b64encode(make_png(96, 96, "dossier")).decode("ascii")
    r_prop = client.put(
        f"/projects/{project_id}/props/红章档案",
        json={"image_base64": img_b64, "trim_transparent": False},
    )
    assert r_prop.status_code == 200, r_prop.text
    assert r_prop.json()["key"] == "红章档案"

    r_list = client.get(f"/projects/{project_id}/props")
    assert r_list.status_code == 200
    assert [item["key"] for item in r_list.json()["props"]] == ["红章档案"]

    r_fx = client.put(
        f"/projects/{project_id}/fx/震屏边框",
        json={"image_base64": img_b64, "trim_transparent": False},
    )
    assert r_fx.status_code == 200, r_fx.text

    r_patch = client.patch(
        f"/episodes/{episode_id}/shots/1/puppet",
        json={
            "overlay": "spotlight",
            "props": [{"key": "红章档案", "target": "凯尔希", "slot": "hand", "enter": "pop"}],
        },
    )
    assert r_patch.status_code == 200, r_patch.text
    assert r_patch.json()["overlay"] == "spotlight"
    assert r_patch.json()["props"][0]["key"] == "红章档案"
    assert fx_library.render_builtin_prop_png("墨镜") is not None


def test_sprite_actions_and_custom_only_fx_mode(tmp_path: Path):
    assert CharacterLayer(character="莫菲丝", action="立绘旋转").action == "spin"
    assert CharacterLayer(character="能天使", action="快速乱跑").action == "dash"
    assert CharacterLayer(character="博士", action="跪下横放").action == "lie_down"
    assert (
        Beat(
            type="dialogue", speaker="莫菲丝", text="我没有！", emotion="慌张", action="跪下横放"
        ).action
        == "跪下横放"
    )

    bg_bytes = make_png(320, 180, "bg-action")
    sprite_bytes = make_png(100, 200, "sprite-action")
    assets_map = {"s3://b/bg.png": bg_bytes, "s3://b/sp.png": sprite_bytes}

    # In custom_only mode, built-in overlay/char FX match overlay="none", fx=()
    clean_spec = PuppetShotSpec(
        background_url="s3://b/bg.png",
        layers=(
            PuppetLayerSpec(
                character="莫菲丝",
                position="center",
                view="front",
                default_expression="neutral",
                scale=1.0,
                enter="none",
                flip=False,
                sprites={("neutral", "base"): "s3://b/sp.png"},
                steady=True,
                action="none",
                fx=(),
            ),
        ),
        cues=(),
        overlay="none",
        library_dir=str(tmp_path),
        fx_mode="custom_only",
    )
    ignored_builtin_spec = PuppetShotSpec(
        background_url="s3://b/bg.png",
        layers=(
            PuppetLayerSpec(
                character="莫菲丝",
                position="center",
                view="front",
                default_expression="neutral",
                scale=1.0,
                enter="none",
                flip=False,
                sprites={("neutral", "base"): "s3://b/sp.png"},
                steady=True,
                action="none",
                fx=("anger", "gloom"),
            ),
        ),
        cues=(),
        overlay="speed_lines",
        library_dir=str(tmp_path),
        fx_mode="custom_only",
    )
    f_clean = compositor.composite_frames(clean_spec, 2, 320, 180, 12, assets_map.__getitem__)
    f_ign = compositor.composite_frames(
        ignored_builtin_spec, 2, 320, 180, 12, assets_map.__getitem__
    )
    assert f_clean[0].tobytes() == f_ign[0].tobytes()

    # Every sprite action renders cleanly even with steady=True
    for act in (
        "spin",
        "wobble_spin",
        "dash",
        "run_away",
        "lie_down",
        "kneel",
        "hop",
        "nod",
        "shake_head",
    ):
        act_spec = PuppetShotSpec(
            background_url="s3://b/bg.png",
            layers=(
                PuppetLayerSpec(
                    character="莫菲丝",
                    position="center",
                    view="front",
                    default_expression="neutral",
                    scale=1.0,
                    enter="none",
                    flip=False,
                    sprites={("neutral", "base"): "s3://b/sp.png"},
                    steady=True,
                    action=act,
                ),
            ),
            cues=(),
            overlay="none",
            library_dir=str(tmp_path),
            fx_mode="custom_only",
        )
        frames = compositor.composite_frames(act_spec, 4, 320, 180, 12, assets_map.__getitem__)
        assert len(frames) == 4
        assert frames[-1].size == (320, 180)
        assert frames[-1].tobytes() != f_clean[0].tobytes()


def test_human_script_review_rewrite_and_storyboard_gate():
    engine = _sqlite_engine()
    project_id = uuid4()
    episode_id = uuid4()
    stamp = utcnow()
    with engine.begin() as conn:
        conn.execute(
            projects.insert().values(
                id=project_id,
                title="审稿测试",
                genre="二创",
                premise="测试人工审改门禁",
                episode_count=1,
                status="scripted",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            characters.insert().values(
                id=uuid4(),
                project_id=project_id,
                name="莫菲丝",
                role="主角",
                personality="优雅",
                appearance_prompt="长发术师装扮，手拿召唤物",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            episodes.insert().values(
                id=episode_id,
                project_id=project_id,
                episode_no=1,
                title="第1集",
                script_json={
                    "episode_no": 1,
                    "scenes": [
                        {
                            "scene_no": 1,
                            "location": "演习场",
                            "time_of_day": "日",
                            "summary": "莫菲丝在演习场被迫害的开场。",
                            "beats": [
                                {"type": "action", "text": "莫菲丝优雅登场。"},
                                {
                                    "type": "dialogue",
                                    "speaker": "莫菲丝",
                                    "text": "优雅，要优雅。",
                                    "emotion": "得意",
                                    "action": "立绘旋转",
                                },
                            ],
                        }
                    ],
                },
                script_review_status="pending",
                status="scripted",
                created_at=stamp,
                updated_at=stamp,
            )
        )

    app = FastAPI()
    app.include_router(script_router)
    app.include_router(storyboard_router)
    app.state.engine = engine
    app.state.provider = object()
    client = TestClient(app)

    # HTML review UI loads
    r_html = client.get("/script-review")
    assert r_html.status_code == 200
    assert "剧本人工审查与改写台" in r_html.text

    # Read script view
    r_get = client.get(f"/episodes/{episode_id}/script")
    assert r_get.status_code == 200
    assert r_get.json()["script_review_status"] == "pending"
    assert r_get.json()["scenes"][0]["beats"][1]["action"] == "立绘旋转"

    # Storyboard split blocked with 409 when require_approved=True
    r_blocked = client.post(
        "/storyboard/split",
        json={"episode_id": str(episode_id), "require_approved": True},
    )
    assert r_blocked.status_code == 409
    assert r_blocked.json()["detail"]["code"] == "SCRIPT_REVIEW_REQUIRED"

    # Human rewrites script with new action annotation and approves
    r_put = client.put(
        f"/episodes/{episode_id}/script",
        json={
            "scenes": [
                {
                    "scene_no": 1,
                    "location": "演习场",
                    "time_of_day": "日",
                    "summary": "人工改写：莫菲丝当场滑跪横放。",
                    "beats": [
                        {"type": "action", "text": "凯尔希拿出档案。"},
                        {
                            "type": "dialogue",
                            "speaker": "莫菲丝",
                            "text": "别念了！我的优雅全毁了！",
                            "emotion": "慌张",
                            "action": "跪下横放",
                        },
                    ],
                }
            ],
            "review_notes": "已改为跪下横放动作",
            "approve": True,
        },
    )
    assert r_put.status_code == 200, r_put.text
    body = r_put.json()
    assert body["script_review_status"] == "approved"
    assert body["script_review_notes"] == "已改为跪下横放动作"
    assert body["scenes"][0]["beats"][1]["action"] == "跪下横放"


def test_unified_stickers_library_fullscreen_and_motion(tmp_path: Path):
    stickers_dir = tmp_path / "stickers"
    stickers_dir.mkdir(parents=True)
    (stickers_dir / "红光边框.png").write_bytes(make_png(64, 64, "red-frame"))
    (stickers_dir / "大墨镜.png").write_bytes(make_png(64, 64, "shades"))

    lib = fx_library.list_local_library(tmp_path)
    assert set(lib["stickers"]) == {"红光边框", "大墨镜"}

    layer_prop = PropLayer(key="红光边框", slot="全屏", motion="颤抖")
    assert layer_prop.slot == "fullscreen"
    assert layer_prop.motion == "shake"

    # Shot accepts "stickers" alias cleanly
    shot = Shot.model_validate(
        {
            "shot_no": 1,
            "scene": "演习场",
            "shot_size": "medium",
            "camera_move": "固定",
            "visual_prompt": "莫菲丝戴上统一素材库墨镜并叠加自定义全屏边框特效。",
            "stickers": [{"key": "红光边框", "slot": "fullscreen", "motion": "pulse"}],
        }
    )
    assert shot.props[0].key == "红光边框"
    assert shot.props[0].slot == "fullscreen"

    bg_bytes = make_png(320, 180, "bg-stick")
    sp_bytes = make_png(100, 200, "sp-stick")
    assets_map = {"s3://b/bg.png": bg_bytes, "s3://b/sp.png": sp_bytes}

    # In custom_only mode: user sticker renders, while missing built-in "墨镜" is skipped
    spec = PuppetShotSpec(
        background_url="s3://b/bg.png",
        layers=(
            PuppetLayerSpec(
                character="莫菲丝",
                position="center",
                view="front",
                default_expression="neutral",
                scale=1.0,
                enter="none",
                flip=False,
                sprites={("neutral", "base"): "s3://b/sp.png"},
                steady=True,
            ),
        ),
        cues=(),
        props=(
            PropLayerSpec(key="红光边框", slot="fullscreen", motion="pulse"),
            PropLayerSpec(key="大墨镜", target="莫菲丝", slot="eyes", motion="float"),
            PropLayerSpec(key="墨镜", target="莫菲丝", slot="eyes"),
        ),
        library_dir=str(tmp_path),
        fx_mode="custom_only",
    )
    frames = compositor.composite_frames(spec, 3, 320, 180, 12, assets_map.__getitem__)
    assert len(frames) == 3
    assert frames[0].size == (320, 180)
