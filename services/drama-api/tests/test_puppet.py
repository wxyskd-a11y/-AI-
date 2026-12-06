"""M7 tests: puppet schema, sprite/background uploads, compositor, colored ASS, and FFmpeg."""

from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sqlalchemy import select

import app.main as main_module
from app.database import make_call_logger
from app.models.script import (
    CharacterLayer,
    DialogueLine,
    Expression,
    Shot,
    ShotSize,
    StoryboardOut,
)
from app.models.tables import assets, characters, episodes, llm_calls, projects, shots, utcnow
from app.project_config import prompt_settings
from app.providers.image.base import ImageRequest, RefImage
from app.providers.image.gemini import GeminiImageProvider
from app.providers.image.mock import MockImageProvider
from app.providers.storage.memory import MemoryStorage
from app.providers.tts.edge import EDGE_VOICES
from app.providers.tts.wav import make_wav
from app.rules import finalize_shots
from app.services import prompts
from app.services.audio_mix import BUILTIN_SFX, SfxCue, build_sfx_track
from app.services.compositor import (
    PuppetCue,
    PuppetLayerSpec,
    PuppetShotSpec,
    composite_frames,
    ease_out_back,
    frame_rms_levels,
)
from app.services.image_prompt import (
    DEFAULT_PUPPET_STYLE_PROMPT,
    build_background_prompt,
    build_sprite_prompt,
)
from app.services.render_media import Caption, make_ass
from app.services.render_tasks import RenderWorker
from app.services.sprite_cutout import CutoutError, RembgCliCutout, add_sticker_outline
from app.services.sprite_tasks import SpriteWorker


def _rgba_png(width: int, height: int, fill: tuple[int, int, int, int]) -> bytes:
    """Create a transparent RGBA PNG with a colored sprite silhouette in the center."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad_x, pad_y = width // 6, height // 8
    draw.ellipse(
        (pad_x, pad_y, width - pad_x, height - pad_y),
        fill=fill,
        outline=(255, 255, 255, 255),
        width=4,
    )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _bg_png(width: int, height: int, fill: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (width, height), fill)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def test_puppet_schema_aliases_and_rules():
    layer_back = CharacterLayer(
        character="管理员",
        position="左",
        view="背面",
        expression="沉思",
        scale=2.5,
        enter="从左滑入",
    )
    assert layer_back.position == "left"
    assert layer_back.view == "back"
    assert layer_back.expression == Expression.thinking
    assert layer_back.scale == 1.6
    assert layer_back.enter == "slide_left"

    shot = Shot(
        shot_no=1,
        scene="入口花园",
        shot_size=ShotSize.medium,
        camera_move="固定",
        visual_prompt="中景，入口花园，管理员与小刻对话，阳光明媚，画面清晰",
        dialogue=[
            DialogueLine(speaker="小刻", text="要吃一个蜜饼吗", emotion="得意地笑"),
            DialogueLine(speaker="管理员", text="怎么回到入口了", emotion="疑惑"),
        ],
        layers=[
            layer_back,
            CharacterLayer(character="小刻", position="右", expression="开心"),
            CharacterLayer(character="小刻", position="中", expression="生气"),  # duplicate dropped
            CharacterLayer(character="角色C", position="中"),
            CharacterLayer(character="角色D", position="右"),  # exceeds cap of 3
        ],
    )
    final = finalize_shots(
        StoryboardOut(shots=[shot]), target_duration_sec=10, render_style="puppet"
    )
    out = final.shots[0]
    assert out.shot_type == "puppet"
    assert out.overlay == "halftone"
    assert out.background == "入口花园"
    assert len(out.layers) == 3
    # Back-view layer is automatically moved to foreground over-the-shoulder slot.
    assert out.layers[0].position == "fg_left"
    assert out.dialogue[0].expression == Expression.smug
    assert out.dialogue[1].expression == Expression.surprised


def test_colored_ass_generates_per_speaker_styles():
    ass = make_ass(
        [
            Caption(0.0, 1.0, "管理员，你去哪里了", speaker="小刻", color="#FFFFFF"),
            Caption(1.0, 2.0, "刚才我们不是在大坝里吗", speaker="管理员", color="#FFE042"),
        ],
        1280,
        720,
    )
    assert "Style: Color_FFFFFF" in ass
    assert "Style: Color_FFE042" in ass
    # ASS uses &H00BBGGRR byte order: #FFE042 -> &H0042E0FF
    assert "&H0042E0FF" in ass
    assert "Color_FFE042,,0,0,0,,刚才我们不是在大坝里吗" in ass


def test_compositor_primitives_and_expression_switch():
    assert ease_out_back(0.0) == pytest.approx(0.0, abs=1e-6)
    assert ease_out_back(0.65) > 1.0  # playful overshoot
    assert ease_out_back(1.0) == pytest.approx(1.0, abs=1e-6)

    loud_wav = make_wav(b"\x00\x20" * 6000)
    silent_wav = make_wav(b"\x00\x00" * 6000)
    assert max(frame_rms_levels(loud_wav, 6, 24)) > 1000
    assert max(frame_rms_levels(silent_wav, 6, 24)) == 0.0

    bg = _bg_png(320, 180, (40, 80, 50))
    spr_neutral = _rgba_png(120, 160, (240, 200, 80, 255))
    spr_happy = _rgba_png(120, 160, (255, 110, 180, 255))
    spr_mouth = _rgba_png(120, 160, (90, 200, 255, 255))
    store = {
        "bg": bg,
        "neutral": spr_neutral,
        "happy": spr_happy,
        "happy_open": spr_mouth,
    }
    spec = PuppetShotSpec(
        background_url="bg",
        layers=(
            PuppetLayerSpec(
                character="小刻",
                position="left",
                view="front",
                default_expression="neutral",
                scale=1.0,
                enter="slide_left",  # exercises off-screen negative-x clipping
                flip=False,
                sprites={
                    ("neutral", "base"): "neutral",
                    ("happy", "base"): "happy",
                    ("happy", "mouth_open"): "happy_open",
                },
            ),
        ),
        cues=(PuppetCue(start=0.5, end=1.0, speaker="小刻", expression="happy"),),
        transition_in="fade_black",
        overlay="halftone",
    )
    frames = composite_frames(spec, 24, 320, 180, 24, store.__getitem__, audio_bytes=loud_wav)
    assert len(frames) == 24
    # Frame 0 is faded to black; frame 6 has settled in; frame 15 switched to happy/mouth_open.
    assert frames[0].getpixel((160, 90))[:3] == (0, 0, 0)
    assert frames[6].tobytes() != frames[15].tobytes()


def test_steady_layer_keeps_its_entrance_and_stays_fixed_during_angry_dialogue():
    store = {
        "bg": _bg_png(320, 180, (40, 80, 50)),
        "sprite": _rgba_png(120, 160, (240, 200, 80, 255)),
    }
    layer = PuppetLayerSpec(
        character="陈",
        position="left",
        view="front",
        default_expression="angry",
        scale=1.0,
        enter="slide_left",
        flip=False,
        sprites={("neutral", "base"): "sprite"},
        steady=True,
    )
    spec = PuppetShotSpec(
        background_url="bg",
        layers=(layer,),
        cues=(PuppetCue(start=0.5, end=0.8, speaker="陈", expression="angry"),),
    )
    frames = composite_frames(spec, 24, 320, 180, 24, store.__getitem__)
    settled = frames[10].tobytes()
    assert frames[0].tobytes() != settled
    assert all(frame.tobytes() == settled for frame in frames[10:])


def test_rig_mouth_open_only_during_its_own_voiced_frames():
    from app.services.compositor import _rig_mouth_tracks

    levels = [1900, 1800, 220, 90, 1700, 1650, 1900, 700, 85, 2200]
    cues = (PuppetCue(0.1, 0.5, "陈", "neutral"), PuppetCue(0.5, 0.9, "星熊", "neutral"))
    tracks = _rig_mouth_tracks(levels, cues, 10)
    assert list(tracks["陈"]) == [0, 1, 1, 0, 1, 0, 0, 0, 0, 0]
    assert list(tracks["星熊"]) == [0, 0, 0, 0, 0, 1, 1, 1, 0, 0]
    assert not any(_rig_mouth_tracks([0.0] * 10, cues, 10)["陈"])


def test_rig_lip_variant_changes_only_the_mouth():
    from app.models.rig import RigPartAsset, RigRead
    from app.services.rig_compositor import PreparedRig

    store = {
        "body": _rgba_png(160, 160, (90, 130, 180, 255)),
        "closed": _rgba_png(160, 160, (100, 40, 60, 255)),
        "open": _rgba_png(160, 160, (230, 120, 140, 255)),
    }
    rig = RigRead(
        character_id=uuid4(),
        view="front",
        width=160,
        height=160,
        parts=[
            RigPartAsset(name="body", url="body"),
            RigPartAsset(name="mouth", parent="body", url="closed", mouth_open_url="open"),
        ],
    )
    prepared = PreparedRig(rig, {}, 160, store.__getitem__, flip=False)
    closed = prepared.frame(0)
    assert closed.getpixel((80, 80)) == (100, 40, 60, 255)
    assert prepared.frame(0, mouth_open=True).getpixel((80, 80)) == (230, 120, 140, 255)
    assert prepared.frame(0).tobytes() == closed.tobytes()


def test_rig_compositor_moves_children_and_keeps_other_parts_fixed():
    from app.models.rig import PartKeyframe, RigPartAsset, RigRead
    from app.services.rig_compositor import PreparedRig

    size = (100, 100)
    coordinates = {"body": (32, 48), "head": (28, 20), "eyes": (45, 25)}
    colors = {"body": (40, 150, 80, 255), "head": (220, 180, 130, 255), "eyes": (20, 30, 60, 255)}
    store = {}
    for name, (x, y) in coordinates.items():
        image = Image.new("RGBA", size)
        ImageDraw.Draw(image).rectangle((x, y, x + 11, y + 10), fill=colors[name])
        with io.BytesIO() as buffer:
            image.save(buffer, format="PNG")
            store[name] = buffer.getvalue()
    rig = RigRead(
        character_id=uuid4(),
        view="front",
        width=size[0],
        height=size[1],
        parts=[
            RigPartAsset(name=name, url=name, parent="head" if name == "eyes" else None)
            for name in coordinates
        ],
    )
    motion = {
        "head": [
            PartKeyframe(time=0),
            PartKeyframe(time=0.2, y=0.12),
            PartKeyframe(time=0.4),
        ]
    }
    rendered = PreparedRig(rig, motion, size[1], store.__getitem__, flip=False)
    original = rendered.frame(0)
    middle = rendered.frame(0.2)
    assert middle.getpixel((34, 53)) == original.getpixel((34, 53)) == colors["body"]
    assert original.getpixel((33, 23)) == colors["head"]
    assert middle.getpixel((33, 23))[3] == 0
    assert middle.getpixel((33, 35)) == colors["head"]
    assert middle.getpixel((50, 40)) == colors["eyes"]
    assert rendered.frame(0.4).tobytes() == original.tobytes()


@pytest.mark.parametrize("rigged", [False, True])
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg")
def test_puppet_http_assets_and_end_to_end_render(engine, configured_env, monkeypatch, rigged):
    storage = MemoryStorage()
    project_id, episode_id = uuid4(), uuid4()
    ceobe_id, admin_id = uuid4(), uuid4()
    stamp = utcnow()
    wav = make_wav(b"\x00\x18" * 12000)  # 0.5s at 24kHz
    audio_url = storage.put("projects/p/ep1/shot1.wav", wav, "audio/wav")

    with engine.begin() as db:
        db.execute(
            projects.insert().values(
                id=project_id,
                title="小刻的蜜饼",
                aspect_ratio="16:9",
                target_duration_sec=60,
                content_mode="fan",
                render_style="puppet",
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        db.execute(
            characters.insert(),
            [
                {
                    "id": ceobe_id,
                    "project_id": project_id,
                    "name": "小刻",
                    "role": "主角",
                    "created_at": stamp,
                    "updated_at": stamp,
                },
                {
                    "id": admin_id,
                    "project_id": project_id,
                    "name": "管理员",
                    "role": "主角",
                    "created_at": stamp,
                    "updated_at": stamp,
                },
            ],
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
        # Note: image_url is intentionally None — puppet shots render from background + sprites!
        db.execute(
            shots.insert().values(
                id=uuid4(),
                episode_id=episode_id,
                shot_no=1,
                scene="花园入口",
                shot_size="medium",
                camera_move="固定",
                visual_prompt="中景，花园入口，管理员背对镜头与小刻对话，阳光明媚画面清晰",
                dialogue_json=[
                    {
                        "speaker": "小刻",
                        "text": "要吃一个蜜饼吗",
                        "emotion": "开心",
                        "expression": "happy",
                    }
                ],
                importance="mid",
                render_mode="still_motion",
                motion_preset="static",
                duration_sec=0.75,
                image_url=None,
                audio_url=audio_url,
                status="audio_done",
                retry_count=0,
                shot_type="puppet",
                background_key="garden",
                layers_json=[
                    {
                        "character": "管理员",
                        "position": "fg_left",
                        "view": "back",
                        "expression": "neutral",
                    },
                    {
                        "character": "小刻",
                        "position": "right",
                        "view": "front",
                        "expression": "neutral",
                        "enter": "slide_right",
                    },
                ],
                transition_in="fade_black",
                overlay="halftone",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        db.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="shot_audio",
                url=audio_url,
                meta_json={
                    "episode_id": str(episode_id),
                    "shot_no": 1,
                    "audio_duration_sec": 0.5,
                    "segments": [
                        {
                            "speaker": "小刻",
                            "voice_id": "v1",
                            "text": "要吃一个蜜饼吗",
                            "start": 0.05,
                            "end": 0.45,
                        }
                    ],
                },
                created_at=stamp,
                updated_at=stamp,
            )
        )

    monkeypatch.setattr(main_module, "initialize_database", lambda *_: None)
    monkeypatch.setattr(main_module, "create_engine_for", lambda *_: engine)
    monkeypatch.setattr(main_module, "S3Storage", lambda **_: storage)

    with TestClient(main_module.create_app()) as client:
        # Before uploading background & sprites, render submit returns a clear 400 error.
        missing = client.post("/render/episode", json={"episode_id": str(episode_id)})
        assert missing.status_code == 400
        assert "缺少背景图" in missing.json()["error"]["message"]

        # Upload background plate.
        r_bg = client.put(
            f"/projects/{project_id}/backgrounds/garden",
            json={"image_base64": _b64(_bg_png(640, 360, (60, 110, 70)))},
        )
        assert r_bg.status_code == 200, r_bg.text
        assert (
            client.get(f"/projects/{project_id}/backgrounds").json()["backgrounds"][0]["key"]
            == "garden"
        )

        # Upload sprites & set per-speaker subtitle colors.
        for char_id, expr, view, variant, color in (
            (ceobe_id, "neutral", "front", "base", (240, 210, 90, 255)),
            (ceobe_id, "happy", "front", "base", (255, 160, 200, 255)),
            (ceobe_id, "happy", "front", "mouth_open", (255, 100, 160, 255)),
            (admin_id, "neutral", "back", "base", (70, 75, 85, 255)),
        ):
            r = client.put(
                f"/characters/{char_id}/sprites/{expr}",
                json={
                    "image_base64": _b64(_rgba_png(200, 260, color)),
                    "view": view,
                    "variant": variant,
                },
            )
            assert r.status_code == 200, r.text

        assert len(client.get(f"/characters/{ceobe_id}/sprites").json()["sprites"]) == 3

        assert (
            client.patch(
                f"/characters/{admin_id}/style", json={"subtitle_color": "#ffe042"}
            ).json()["subtitle_color"]
            == "#FFE042"
        )
        assert (
            client.patch(
                f"/characters/{ceobe_id}/style", json={"subtitle_color": "#ffffff"}
            ).status_code
            == 200
        )
        assert (
            client.patch(
                f"/characters/{ceobe_id}/style", json={"subtitle_color": "yellow"}
            ).status_code
            == 422
        )

        # Patch shot puppet layout works and returns updated ShotRead.
        patched = client.patch(
            f"/episodes/{episode_id}/shots/1/puppet",
            json={"transition_in": "flash", "overlay": "halftone"},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["transition_in"] == "flash"

        if rigged:
            rig_path = f"/characters/{ceobe_id}/rigs/front"
            assert client.get(rig_path).status_code == 404
            parts = [
                {"name": "body", "image_base64": _b64(_rgba_png(100, 120, (200, 50, 60, 255)))},
                {"name": "head", "image_base64": _b64(_rgba_png(100, 120, (50, 200, 60, 255)))},
            ]
            invalid_parent = [
                {"name": "body", "parent": "body", "image_base64": parts[0]["image_base64"]}
            ]
            assert client.put(rig_path, json={"parts": invalid_parent}).status_code == 422
            bad_size = [
                parts[0],
                {"name": "head", "image_base64": _b64(_rgba_png(100, 121, (50, 200, 60, 255)))},
            ]
            assert client.put(rig_path, json={"parts": bad_size}).status_code == 400
            uploaded = client.put(rig_path, json={"parts": parts})
            assert uploaded.status_code == 200, uploaded.text
            assert uploaded.json() == client.get(rig_path).json()

            layer = {
                "character": "小刻",
                "position": "right",
                "steady": True,
                "part_motion": {"absent": [{"time": 0}]},
            }
            layout_path = f"/episodes/{episode_id}/shots/1/puppet"
            bad = client.patch(layout_path, json={"layers": [layer]})
            assert bad.status_code == 400 and "absent" in bad.json()["error"]["message"]
            layer["part_motion"] = {"head": [{"time": 0}, {"time": 0.35, "y": 0.05}, {"time": 0.7}]}
            patched = client.patch(layout_path, json={"layers": [layer]})
            assert patched.status_code == 200, patched.text
            assert patched.json()["layers"][0]["part_motion"]["head"][1]["y"] == 0.05
            removal = client.put(rig_path, json={"parts": parts[:1]})
            assert removal.status_code == 400 and "head" in removal.json()["error"]["message"]
            assert len(client.get(rig_path).json()["parts"]) == 2

        # Now submit and execute the real FFmpeg render.
        accepted = client.post("/render/episode", json={"episode_id": str(episode_id)})
        assert accepted.status_code == 202, accepted.text
        task_id = accepted.json()["task_id"]

        assert RenderWorker(engine, storage).run_once()
        done = client.get(f"/render/tasks/{task_id}").json()
        assert done["status"] == "completed", done
        video_url = done["result"]["video_url"]
        assert done["result"]["width"] == 1280
        assert done["result"]["height"] == 720

        # Verify the rendered MP4 via ffprobe.
        _, key = video_url.split("://", 1)[1].split("/", 1)
        mp4_bytes = storage.read(key)
        probe = json.loads(
            subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_streams", "-of", "json", "pipe:0"],
                input=mp4_bytes,
            )
        )
        v_stream, a_stream = probe["streams"]
        assert (v_stream["width"], v_stream["height"]) == (1280, 720)
        assert v_stream["codec_name"] == "h264"
        assert a_stream["codec_name"] == "aac"
        with engine.connect() as db:
            assert db.execute(select(shots.c.status)).scalar_one() == "rendered"


def test_sticker_outline_and_transparent_trim():
    # 100x100 transparent canvas with a 20x20 opaque square in the center.
    img = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 59, 59), fill=(220, 60, 90, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    outlined = add_sticker_outline(buf.getvalue(), outline_px=4, trim=True)
    with Image.open(io.BytesIO(outlined)) as out:
        # 20x20 trimmed + (4 + 2) * 2 padding = 32x32
        assert out.size == (32, 32)
        # Corner stays transparent.
        assert out.getpixel((0, 0))[3] == 0
        # 2px outside the red square is white sticker border.
        assert out.getpixel((4, 16)) == (255, 255, 255, 255)
        # Center stays original red fill.
        assert out.getpixel((16, 16)) == (220, 60, 90, 255)


def test_rembg_cli_cutout_invokes_isnet_anime(monkeypatch):
    recorded: list[list[str]] = []
    expected_png = _rgba_png(40, 40, (255, 200, 0, 255))

    def fake_run(cmd, **_kwargs):
        recorded.append(cmd)
        # Write the simulated cutout PNG to the output path argument.
        with open(cmd[-1], "wb") as f:
            f.write(expected_png)

    monkeypatch.setattr("app.services.sprite_cutout.subprocess.run", fake_run)
    provider = RembgCliCutout(binary="C:/fake/rembg.exe", model="isnet-anime")
    result = provider.remove_background(_bg_png(40, 40, (0, 255, 0)))
    assert result == expected_png
    assert recorded[0][:4] == ["C:/fake/rembg.exe", "i", "-m", "isnet-anime"]

    monkeypatch.setattr("app.services.sprite_cutout.shutil.which", lambda _: None)
    with pytest.raises(CutoutError) as exc:
        RembgCliCutout(binary=None).remove_background(b"abc")
    assert exc.value.code == "REMBG_UNAVAILABLE"


def test_sprite_upload_with_auto_cutout_and_outline(engine, configured_env, monkeypatch):
    storage = MemoryStorage()
    project_id, char_id = uuid4(), uuid4()
    stamp = utcnow()
    with engine.begin() as db:
        db.execute(
            projects.insert().values(
                id=project_id,
                title="cutout-test",
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        db.execute(
            characters.insert().values(
                id=char_id,
                project_id=project_id,
                name="小刻",
                created_at=stamp,
                updated_at=stamp,
            )
        )

    class FakeCutout:
        def __init__(self):
            self.calls = 0

        def remove_background(self, _data: bytes) -> bytes:
            self.calls += 1
            return _rgba_png(80, 100, (240, 200, 80, 255))

    fake = FakeCutout()
    monkeypatch.setattr(main_module, "initialize_database", lambda *_: None)
    monkeypatch.setattr(main_module, "create_engine_for", lambda *_: engine)
    monkeypatch.setattr(main_module, "S3Storage", lambda **_: storage)
    monkeypatch.setattr(main_module, "RembgCliCutout", lambda **_: fake)

    with TestClient(main_module.create_app()) as client:
        resp = client.put(
            f"/characters/{char_id}/sprites/happy",
            json={
                "image_base64": _b64(_bg_png(80, 100, (255, 255, 255))),
                "auto_cutout": True,
                "outline_px": 4,
            },
        )
        assert resp.status_code == 200, resp.text
        assert fake.calls == 1
        body = resp.json()
        assert body["url"].endswith(".png")
        assert body["width"] > 0 and body["height"] > 0


def test_build_sprite_and_background_prompts():
    project = {"aspect_ratio": "16:9", "content_mode": "fan", "style_notes": None}
    char = {"name": "刻俄柏", "appearance_prompt": "蜂蜜金长发、黑尖狗耳、玫红瞳、白黑黄外套"}

    prompt = build_sprite_prompt(
        project,
        char,
        expression="happy",
        view="front",
        variant="mouth_open",
        has_char_ref=True,
        has_style_ref=True,
    )
    assert DEFAULT_PUPPET_STYLE_PROMPT in prompt
    assert "官方原版正常头身比" in prompt
    assert "Q 版" not in prompt and "Q版" not in prompt and "2.2 头身" not in prompt
    assert "刻俄柏" in prompt
    assert "嘴巴改为清晰张开" in prompt
    assert "画风参考图" in prompt
    assert "角色官方立绘参考图" in prompt

    bg_prompt = build_background_prompt(project, "罗德岛阳光花园入口，远处有城市轮廓")
    assert "绝对不要出现任何人物" in bg_prompt
    assert "16:9" in bg_prompt


def test_gemini_payload_distinguishes_style_char_and_base_refs():
    provider = GeminiImageProvider(api_key="test-key")
    png = _bg_png(16, 16, (10, 20, 30))
    req = ImageRequest(
        prompt="生成小刻开心立绘",
        aspect_ratio="1:1",
        purpose="character_sprite",
        ref_images=[
            RefImage(name="官方立绘画风", data=png, content_type="image/png", role="style"),
            RefImage(name="刻俄柏", data=png, content_type="image/png", role="character"),
            RefImage(name="基准立绘", data=png, content_type="image/png", role="base_sprite"),
        ],
    )
    payload = provider.build_payload(req)
    texts = [p["text"] for p in payload["contents"][0]["parts"] if "text" in p]
    assert any("画风参考图" in t for t in texts)
    assert any("角色参考图" in t for t in texts)
    assert any("同角色基准立绘参考图" in t for t in texts)


def test_async_sprite_generation_pipeline_and_dedup(engine, configured_env, monkeypatch):
    storage = MemoryStorage()
    project_id, char_id = uuid4(), uuid4()
    stamp = utcnow()
    with engine.begin() as db:
        db.execute(
            projects.insert().values(
                id=project_id,
                title="sprite-gen",
                content_mode="fan",
                render_style="puppet",
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        db.execute(
            characters.insert().values(
                id=char_id,
                project_id=project_id,
                name="刻俄柏",
                appearance_prompt="蜂蜜金微卷长发，黑尖狗耳，玫红瞳",
                created_at=stamp,
                updated_at=stamp,
            )
        )

    seen_roles: list[list[str]] = []
    mock_img = MockImageProvider()

    class RecordingProvider:
        name = "mock"
        model = "mock-png-v1"

        def generate(self, request: ImageRequest):
            seen_roles.append([ref.role for ref in request.ref_images])
            return mock_img.generate(request)

    class FakeCutout:
        def remove_background(self, _data: bytes) -> bytes:
            return _rgba_png(64, 64, (240, 200, 80, 255))

    monkeypatch.setattr(main_module, "initialize_database", lambda *_: None)
    monkeypatch.setattr(main_module, "create_engine_for", lambda *_: engine)
    monkeypatch.setattr(main_module, "S3Storage", lambda **_: storage)

    with TestClient(main_module.create_app()) as client:
        r_style = client.put(
            f"/projects/{project_id}/style-ref",
            json={"image_base64": _b64(_bg_png(64, 64, (27, 26, 64)))},
        )
        assert r_style.status_code == 200, r_style.text
        r_ref = client.put(
            f"/characters/{char_id}/ref-image",
            json={"image_base64": _b64(_bg_png(64, 64, (200, 180, 120)))},
        )
        assert r_ref.status_code == 200, r_ref.text

        payload = {
            "expressions": ["neutral", "happy"],
            "views": ["front"],
            "variants": ["base", "mouth_open"],
            "auto_cutout": True,
            "outline_px": 4,
        }
        accepted = client.post(f"/characters/{char_id}/sprites/generate", json=payload)
        assert accepted.status_code == 202, accepted.text
        # Active task deduplication returns the same task_id.
        dup = client.post(f"/characters/{char_id}/sprites/generate", json=payload)
        assert dup.json()["task_id"] == accepted.json()["task_id"]

        worker = SpriteWorker(
            engine, RecordingProvider(), storage, make_call_logger(engine), FakeCutout()
        )
        assert worker.run_once()

        done = client.get(accepted.headers["location"]).json()
        assert done["status"] == "completed", done
        assert done["result"]["generated"] == 4
        assert done["result"]["skipped"] == 0
        # "base" receives [style, character]; "mouth_open" adds [base_sprite].
        assert seen_roles == [
            ["style", "character"],
            ["style", "character", "base_sprite"],
            ["style", "character"],
            ["style", "character", "base_sprite"],
        ]
        assert len(client.get(f"/characters/{char_id}/sprites").json()["sprites"]) == 4

        # Second run with overwrite=False skips all 4 existing slots.
        second = client.post(f"/characters/{char_id}/sprites/generate", json=payload)
        assert worker.run_once()
        second_done = client.get(second.headers["location"]).json()
        assert second_done["result"]["skipped"] == 4
        assert second_done["result"]["generated"] == 0

        with engine.connect() as db:
            purposes = db.execute(select(llm_calls.c.purpose)).scalars().all()
            assert purposes.count("character_sprite") == 4


def test_builtin_sfx_and_skit_puppet_prompts_and_jp_voices(tmp_path):
    cues = [SfxCue(offset_sec=i * 0.2, key=name) for i, name in enumerate(BUILTIN_SFX)]
    sfx_wav = build_sfx_track(tmp_path, 48_000 * 2, cues)
    assert sfx_wav is not None and sfx_wav.stat().st_size > 1000

    base_vars = {
        "TITLE_HINT": "小刻的蜜饼",
        "GENRE": "二次元日常搞笑",
        "PREMISE": "小刻想吃蜜饼",
        "EPISODE_COUNT": 1,
        "STYLE_NOTES": "明日方舟官方立绘风",
        "DIALOGUE_MIN_CHARS": 360,
        "CHARACTER_MIN": 2,
        "CHARACTER_MAX": 4,
        "OUTLINE_SCHEMA": "{}",
        "DRAMA_TITLE": "小刻的蜜饼",
        "LOGLINE": "搞笑日常",
        "EPISODE_NO": 1,
        "EPISODE_TITLE": "第1集",
        "EPISODE_SUMMARY": "铺垫反转",
        "END_HOOK": "递蜜饼",
        "PREV_RECAP": "",
        "CHARACTERS": "- 小刻",
        "SCENE_MIN": 2,
        "SCENE_MAX": 3,
        "EPISODE_SCHEMA": "{}",
        "SCRIPT_JSON": {"scenes": []},
        "MAX_HIGH": 2,
        "SHOT_SIZES": "medium, close_up",
        "MOTION_PRESETS": "static, push_in",
        "SHOT_SCHEMA": "{}",
        **prompt_settings("16:9", 120),
    }
    for name in ("outline_skit", "episode_skit", "storyboard_puppet"):
        rendered = prompts.render(name, **base_vars)
        assert "{{" not in rendered

    jp_ids = {v.voice_id for v in EDGE_VOICES}
    assert {"ja-JP-NanamiNeural", "ja-JP-KeitaNeural"} <= jp_ids


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg")
def test_1080p_render_with_bgm_ducking_sfx_and_flush_anchor(engine, configured_env, monkeypatch):
    storage = MemoryStorage()
    project_id, episode_id, char_id = uuid4(), uuid4(), uuid4()
    stamp = utcnow()
    voice_wav = make_wav(b"\x00\x20" * 12000)
    bgm_wav = make_wav(b"\x00\x0c" * 24000)
    custom_sfx_wav = make_wav(b"\x00\x15" * 4000)
    audio_url = storage.put("projects/p/ep1/shot1.wav", voice_wav, "audio/wav")

    with engine.begin() as db:
        db.execute(
            projects.insert().values(
                id=project_id,
                title="1080p-mix-test",
                aspect_ratio="16:9",
                content_mode="fan",
                render_style="puppet",
                status="storyboarded",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        db.execute(
            characters.insert().values(
                id=char_id,
                project_id=project_id,
                name="小刻",
                subtitle_color="#FFE042",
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
            shots.insert().values(
                id=uuid4(),
                episode_id=episode_id,
                shot_no=1,
                scene="花园",
                shot_size="medium",
                camera_move="固定",
                visual_prompt="中景，花园入口，小刻开心滑入打招呼，阳光明媚画面清晰",
                dialogue_json=[
                    {
                        "speaker": "小刻",
                        "text": "要吃蜜饼吗！",
                        "emotion": "开心",
                        "expression": "happy",
                    }
                ],
                importance="mid",
                render_mode="still_motion",
                motion_preset="static",
                duration_sec=0.75,
                image_url=None,
                audio_url=audio_url,
                status="audio_done",
                retry_count=0,
                shot_type="puppet",
                background_key="garden",
                layers_json=[
                    {
                        "character": "小刻",
                        "position": "center",
                        "view": "front",
                        "expression": "happy",
                        "anchor": "flush",
                    }
                ],
                transition_in="cut",
                overlay="halftone",
                sfx_json=["boing", "ding"],
                created_at=stamp,
                updated_at=stamp,
            )
        )
        db.execute(
            assets.insert().values(
                id=uuid4(),
                project_id=project_id,
                kind="shot_audio",
                url=audio_url,
                meta_json={
                    "episode_id": str(episode_id),
                    "shot_no": 1,
                    "audio_duration_sec": 0.5,
                    "segments": [
                        {
                            "speaker": "小刻",
                            "voice_id": "v1",
                            "text": "要吃蜜饼吗！",
                            "start": 0.05,
                            "end": 0.45,
                        }
                    ],
                },
                created_at=stamp,
                updated_at=stamp,
            )
        )

    monkeypatch.setattr(main_module, "initialize_database", lambda *_: None)
    monkeypatch.setattr(main_module, "create_engine_for", lambda *_: engine)
    monkeypatch.setattr(main_module, "S3Storage", lambda **_: storage)

    with TestClient(main_module.create_app()) as client:
        # Switch to 1080p + skit format via PATCH /projects/{id}/settings.
        settings_resp = client.patch(
            f"/projects/{project_id}/settings",
            json={"output_resolution": "1080p", "script_format": "skit", "bgm_volume": 0.25},
        )
        assert settings_resp.status_code == 200, settings_resp.text
        assert settings_resp.json()["output_resolution"] == "1080p"

        assert (
            client.put(
                f"/projects/{project_id}/bgm",
                json={"audio_base64": _b64(bgm_wav), "volume": 0.22},
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/projects/{project_id}/sfx/ding",
                json={"audio_base64": _b64(custom_sfx_wav)},
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/projects/{project_id}/backgrounds/garden",
                json={"image_base64": _b64(_bg_png(640, 360, (80, 140, 90)))},
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/characters/{char_id}/sprites/happy",
                json={"image_base64": _b64(_rgba_png(200, 200, (240, 210, 90, 255)))},
            ).status_code
            == 200
        )

        accepted = client.post("/render/episode", json={"episode_id": str(episode_id)})
        assert accepted.status_code == 202, accepted.text
        assert RenderWorker(engine, storage).run_once()
        done = client.get(accepted.headers["location"]).json()
        assert done["status"] == "completed", done
        assert (done["result"]["width"], done["result"]["height"]) == (1920, 1080)

        _, key = done["result"]["video_url"].split("://", 1)[1].split("/", 1)
        mp4_bytes = storage.read(key)
        probe = json.loads(
            subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_streams", "-of", "json", "pipe:0"],
                input=mp4_bytes,
            )
        )
        v_stream, a_stream = probe["streams"]
        assert (v_stream["width"], v_stream["height"]) == (1920, 1080)
        assert v_stream["codec_name"] == "h264"
        assert a_stream["codec_name"] == "aac"
