"""Exercise the running n8n, FastAPI, PostgreSQL, MinIO and FFmpeg path."""

import argparse
import base64
import io
import os
import time
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import httpx
from PIL import Image, ImageDraw
from sqlalchemy import select, update

from app.config import Settings
from app.database import create_engine_for
from app.models.tables import characters, episodes, projects, shots, utcnow
from app.providers.storage.s3 import S3Storage


def png(image):
    with io.BytesIO() as out:
        image.save(out, format="PNG")
        return base64.b64encode(out.getvalue()).decode("ascii")


def part(name, pivot, paint, *, parent=None):
    image = Image.new("RGBA", (480, 620))
    paint(ImageDraw.Draw(image))
    return {
        "name": name,
        "parent": parent,
        "pivot_x": pivot[0] / image.width,
        "pivot_y": pivot[1] / image.height,
        "image_base64": png(image),
    }


INK = "#2c304c"


def draw_body(draw):
    draw.rounded_rectangle(
        (155, 298, 325, 558), radius=44, fill="#5273b8", outline=INK, width=7
    )
    draw.rounded_rectangle((219, 278, 265, 338), radius=18, fill="#f7c398")
    draw.ellipse((158, 502, 231, 577), fill=INK)
    draw.ellipse((249, 502, 322, 577), fill=INK)


def draw_head(draw):
    draw.ellipse((120, 65, 360, 309), fill="#f7c398", outline=INK, width=7)
    draw.pieslice((119, 55, 361, 294), 180, 360, fill="#4e5279", outline=INK, width=7)
    draw.ellipse((176, 187, 194, 217), fill=INK)
    draw.ellipse((283, 187, 301, 217), fill=INK)
    draw.arc((224, 218, 256, 249), 10, 170, fill=INK, width=5)


def draw_arm(draw):
    draw.rounded_rectangle(
        (302, 316, 351, 461), radius=22, fill="#5273b8", outline=INK, width=7
    )


def draw_hand(draw):
    draw.ellipse((310, 441, 354, 489), fill="#f7c398", outline=INK, width=7)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.getenv("DRAMA_RIG_SMOKE") != "1":
        parser.error("DRAMA_RIG_SMOKE=1 is required for the local integration run.")

    settings = Settings(
        _env_file=args.env_file,
        db_host="127.0.0.1",
        minio_endpoint="http://127.0.0.1:9000",
    )
    engine = create_engine_for(settings)
    project, episode, character, shot = [
        uuid5(NAMESPACE_URL, f"urn:ai-short-drama:rig-smoke-v1:{kind}")
        for kind in ("project", "episode", "character", "shot")
    ]
    with engine.begin() as db:
        found = db.execute(
            select(projects.c.id).where(projects.c.id == project)
        ).scalar_one_or_none()
        if found is None:
            now = utcnow()
            db.execute(
                projects.insert().values(
                    id=project,
                    title="部件分层 · 点头和挥手验证",
                    aspect_ratio="16:9",
                    output_resolution="1080p",
                    target_duration_sec=3,
                    status="storyboarded",
                    render_style="puppet",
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
                characters.insert().values(
                    id=character,
                    project_id=project,
                    name="测试人偶",
                    created_at=now,
                    updated_at=now,
                )
            )
            db.execute(
                shots.insert().values(
                    id=shot,
                    episode_id=episode,
                    shot_no=1,
                    scene="部件测试",
                    shot_size="medium",
                    camera_move="固定",
                    visual_prompt="固定中景，测试人偶在浅色室内单独点头并挥手，其他部位保持稳定",
                    dialogue_json=[],
                    importance="mid",
                    render_mode="still_motion",
                    motion_preset="static",
                    duration_sec=2.7,
                    status="pending",
                    retry_count=0,
                    shot_type="puppet",
                    background_key="parts-demo",
                    layers_json=[],
                    created_at=now,
                    updated_at=now,
                )
            )
        else:
            db.execute(
                update(shots)
                .where(shots.c.id == shot, shots.c.visual_prompt == "部件分层测试")
                .values(
                    visual_prompt="固定中景，测试人偶在浅色室内单独点头并挥手，其他部位保持稳定"
                )
            )
    engine.dispose()

    rig = [
        part("body", (239, 323), draw_body),
        part("arm", (321, 334), draw_arm, parent="body"),
        part("hand", (326, 449), draw_hand, parent="arm"),
        part("head", (240, 285), draw_head, parent="body"),
    ]
    background = Image.new("RGB", (960, 540), "#e7e7f2")
    ImageDraw.Draw(background).rectangle((0, 463, 960, 540), fill="#d5d5e5")
    endpoints = "http://127.0.0.1:8000", "http://127.0.0.1:5678"
    with httpx.Client(timeout=25.0, trust_env=False) as client:
        api, n8n = endpoints
        uploaded = client.put(
            f"{api}/projects/{project}/backgrounds/parts-demo",
            json={"image_base64": png(background)},
        )
        uploaded.raise_for_status()

        response = client.post(
            f"{n8n}/webhook/drama-rig-upload",
            json={"character_id": str(character), "view": "front", "parts": rig},
        )
        print("Upload:", response.status_code, flush=True)
        response.raise_for_status()
        assert [part["name"] for part in response.json()["parts"]] == [
            part["name"] for part in rig
        ]

        layer = {
            "character": "测试人偶",
            "position": "center",
            "anchor": "stand",
            "steady": True,
            "use_rig": True,
            "part_motion": {
                "head": [
                    {"time": 0.2},
                    {"time": 0.44, "y": 0.025, "scale_y": 0.94},
                    {"time": 0.68},
                ],
                "arm": [
                    {"time": 0.85},
                    {"time": 1.20, "rotation": -85},
                    {"time": 1.47, "rotation": -103},
                    {"time": 1.72, "rotation": -76},
                    {"time": 1.97, "rotation": -92},
                    {"time": 2.35},
                ],
            },
        }
        response = client.post(
            f"{n8n}/webhook/drama-rig-render",
            json={"episode_id": str(episode), "shot_no": 1, "layers": [layer]},
        )
        response.raise_for_status()
        assert response.status_code == 202, response.text
        queued = response.json()
        print("Render queued:", queued["task_id"], flush=True)
        deadline = time.monotonic() + 180
        while True:
            response = client.get(f"{api}{queued['status_path']}")
            response.raise_for_status()
            state = response.json()
            if state["status"] == "completed":
                break
            if state["status"] == "failed" or time.monotonic() >= deadline:
                raise RuntimeError(state)
            time.sleep(2)

    attrs = state["result"]
    url = attrs["video_url"]
    storage = S3Storage(
        endpoint=settings.minio_endpoint,
        bucket=settings.minio_bucket,
        access_key=settings.minio_root_user,
        secret_key=settings.minio_root_password.get_secret_value(),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(storage.read(url.split("/", 3)[3]))
    storage.close()
    print(
        "Rendered:", attrs["width"], attrs["height"], attrs["duration_sec"], args.output
    )


if __name__ == "__main__":
    main()
