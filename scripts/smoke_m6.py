"""Verify M6 hard-rule reviews (script / images / final) and manual approval against live stack."""

from __future__ import annotations

import os
import sys
import time

import httpx
from smoke_m1 import DEFAULT_PREMISE, build_provider

from app.config import load_settings
from app.database import create_engine_for
from app.models.script import OutlineRequest
from app.services.script_service import create_outline, generate_episode_script
from app.services.storyboard_service import split_storyboard


def _wait(client: httpx.Client, path: str, timeout_sec: float = 180.0) -> dict:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        resp = client.get(path)
        resp.raise_for_status()
        body = resp.json()
        if body["status"] == "completed":
            return body
        if body["status"] in {"failed", "partial_failed"}:
            raise RuntimeError(
                f"Task {path} ended with {body['status']} ({body.get('error_code')})"
            )
        time.sleep(0.5)
    raise TimeoutError(f"Timed out waiting for {path}")


def main() -> int:
    if os.environ.get("RUN_M6_SMOKE") != "1":
        print("Set RUN_M6_SMOKE=1 to run the M6 review gate smoke check.", file=sys.stderr)
        return 2

    settings = load_settings()
    engine = create_engine_for(settings)
    try:
        provider = build_provider(engine, live=False, aspect_ratio="16:9", target_duration_sec=24)
        outline = create_outline(
            engine,
            provider,
            OutlineRequest(
                genre="科幻二创",
                premise=DEFAULT_PREMISE,
                episode_count=3,
                style_notes="二次元科幻废土动画赛璐璐厚涂质感，冷调工业光影",
                aspect_ratio="16:9",
                target_duration_sec=24,
                content_mode="fan",
            ),
        )
        ep_id = outline.episode_ids[1]
        generate_episode_script(engine, provider, ep_id)
        split_storyboard(engine, provider, ep_id)

        api = os.environ.get("M6_API_URL", "http://127.0.0.1:8000")
        with httpx.Client(base_url=api, timeout=30.0, trust_env=False) as client:
            # 1. Script review: budget gate + compliance + manual approval.
            script_rev = client.post(
                "/review/run",
                json={"episode_id": str(ep_id), "stage": "script", "require_manual_approval": True},
            )
            script_rev.raise_for_status()
            s_body = script_rev.json()
            assert s_body["auto_status"] in {"pass", "warn"}
            assert s_body["decision"] == "pending"

            approved_script = client.post(
                f"/review/{s_body['review_id']}/decision",
                json={"decision": "approved", "reviewer_note": "分镜节奏与预算通过"},
            )
            approved_script.raise_for_status()
            assert approved_script.json()["decision"] == "approved"

            # 2. Run M2 voice + M3 character refs + M3 shot images.
            t_refs = client.post(
                "/image/character-refs", json={"project_id": str(outline.project_id)}
            )
            t_refs.raise_for_status()
            _wait(client, f"/image/tasks/{t_refs.json()['task_id']}")

            t_voice = client.post("/voice/synthesize", json={"episode_id": str(ep_id)})
            t_voice.raise_for_status()
            t_img = client.post("/image/generate", json={"episode_id": str(ep_id)})
            t_img.raise_for_status()
            _wait(client, f"/voice/tasks/{t_voice.json()['task_id']}")
            _wait(client, f"/image/tasks/{t_img.json()['task_id']}")

            # 3. Images review against real MinIO PNGs.
            img_rev = client.post(
                "/review/run",
                json={
                    "episode_id": str(ep_id),
                    "stage": "images",
                    "require_manual_approval": False,
                },
            )
            img_rev.raise_for_status()
            i_body = img_rev.json()
            assert i_body["auto_status"] == "pass", i_body
            assert i_body["decision"] == "approved"
            assert not i_body["flagged_shots"]

            # 4. Render M4 MP4 + SRT, then run final review + manual approval.
            t_render = client.post("/render/episode", json={"episode_id": str(ep_id)})
            t_render.raise_for_status()
            _wait(client, f"/render/tasks/{t_render.json()['task_id']}")

            final_rev = client.post(
                "/review/run",
                json={"episode_id": str(ep_id), "stage": "final", "require_manual_approval": True},
            )
            final_rev.raise_for_status()
            f_body = final_rev.json()
            assert f_body["auto_status"] == "pass", f_body
            assert f_body["decision"] == "pending"
            assert f_body["metrics"]["video"]["width"] == 1280
            assert f_body["metrics"]["video"]["height"] == 720
            assert len(f_body["metrics"]["publish_checklist"]) >= 3

            final_ok = client.post(
                f"/review/{f_body['review_id']}/decision",
                json={
                    "decision": "approved",
                    "reviewer_note": "成片清晰，音画与字幕同步，准予发布",
                },
            )
            final_ok.raise_for_status()
            assert final_ok.json()["decision"] == "approved"

            summary = client.get(f"/episodes/{ep_id}/reviews")
            summary.raise_for_status()
            sum_body = summary.json()
            assert sum_body["episode_status"] == "approved"
            assert set(sum_body["latest_by_stage"]) == {"script", "images", "final"}

        dur = f_body["metrics"]["video"]["duration_sec"]
        print(
            f"M6 smoke passed: script/images/final reviews verified, "
            f"episode={ep_id} approved ({dur}s 1280x720 MP4)."
        )
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
