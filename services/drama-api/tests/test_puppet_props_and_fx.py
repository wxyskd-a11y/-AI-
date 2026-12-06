"""Tests for M9 puppet props layer, procedural manga FX, extended overlays, and local library."""

from __future__ import annotations

import base64
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.models.script import CharacterLayer, PropLayer, Shot
from app.models.tables import episodes, metadata, projects, shots, utcnow
from app.providers.image.png import make_png
from app.providers.storage.base import ObjectStorage
from app.routers.puppet import router as puppet_router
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
