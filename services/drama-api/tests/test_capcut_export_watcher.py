"""Unit tests for the local CapCut export directory watcher."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "capcut_export_watcher.py"
SPEC = importlib.util.spec_from_file_location("capcut_export_watcher", SCRIPT_PATH)
assert SPEC and SPEC.loader
watcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watcher)


def valid_mp4_bytes(tag: bytes = b"a") -> bytes:
    return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (tag * 12000)


def test_match_target_job_priority_and_ambiguity():
    id_a, id_b = str(uuid4()), str(uuid4())
    jobs = [
        {"render_task_id": id_a, "project_title": "请在叹气后取货", "status": "awaiting_edit"},
        {"render_task_id": id_b, "project_title": "另一部短剧", "status": "awaiting_edit"},
        {"render_task_id": str(uuid4()), "project_title": "已审核", "status": "approved"},
    ]

    assert watcher.match_target_job(f"export-{id_b}.mp4", jobs)["render_task_id"] == id_b
    assert (
        watcher.match_target_job("请在叹气后取货 · 第 1 集 · 精剪.mp4", jobs)["render_task_id"]
        == id_a
    )
    assert watcher.match_target_job("random.mp4", jobs) is None
    assert watcher.match_target_job("random.mp4", [jobs[0]])["render_task_id"] == id_a
    assert (
        watcher.match_target_job("random.mp4", jobs, preferred_id=id_b)["render_task_id"] == id_b
    )


def test_local_api_rejects_non_loopback():
    with pytest.raises(ValueError):
        watcher.LocalReviewAPI("http://example.com:8000")
    api = watcher.LocalReviewAPI("http://127.0.0.1:8000")
    assert api.review_url("abc") == "http://127.0.0.1:8000/final-review?render_task_id=abc"


def test_scan_once_waits_for_settle_uploads_once_and_tracks_gemini(tmp_path: Path):
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    state_path = tmp_path / "state.json"

    source_id, edited_id = str(uuid4()), str(uuid4())
    uploads: list[tuple[str, Path]] = []
    poll_state = {"status": "queued", "report": None}

    class FakeAPI:
        def review_url(self, rid: str) -> str:
            return f"http://127.0.0.1:8000/final-review?render_task_id={rid}"

        def list_jobs(self):
            return [
                {
                    "render_task_id": source_id,
                    "project_title": "请在叹气后取货",
                    "episode_no": 1,
                    "status": "awaiting_edit",
                }
            ]

        def upload_export(self, rid: str, path: Path):
            uploads.append((rid, path))
            return {"render_task_id": edited_id, "status": "queued"}

        def get_job(self, rid: str):
            assert rid == edited_id
            return {"render_task_id": rid, **poll_state}

    mp4 = export_dir / "请在叹气后取货 · 第 1 集 · 精剪.mp4"
    mp4.write_bytes(valid_mp4_bytes())
    (export_dir / "in_progress.mp4.tmp").write_bytes(valid_mp4_bytes(b"b"))

    seen: dict[Path, tuple[int, int, float]] = {}
    api = FakeAPI()

    def run_pass(now_sec: float):
        return watcher.scan_once(
            api, export_dir, state_path, seen, settle_sec=3.0, now_fn=lambda: now_sec
        )

    # Pass 1: first sight -> records signature, does not upload yet
    assert run_pass(10.0) == []
    assert uploads == []

    # Pass 2: still within settle window -> does not upload
    assert run_pass(12.0) == []
    assert uploads == []

    # Pass 3: settled -> uploads once
    records = run_pass(14.0)
    assert len(records) == 1
    assert records[0]["edited_render_task_id"] == edited_id
    assert uploads == [(source_id, mp4)]

    # Pass 4: Gemini finishes -> state updates to awaiting_human, no duplicate upload
    poll_state["status"] = "awaiting_human"
    poll_state["report"] = {"summary": "字幕清晰，节奏连贯", "findings": []}
    assert run_pass(20.0) == []
    assert len(uploads) == 1
    saved = watcher.load_state(state_path)
    assert saved["tracking"][edited_id]["status"] == "awaiting_human"
    assert saved["tracking"][edited_id]["summary"] == "字幕清晰，节奏连贯"
