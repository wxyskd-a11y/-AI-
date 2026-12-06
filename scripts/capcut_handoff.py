"""Stage rough cuts in CapCut's Windows local draft library."""

from __future__ import annotations

import argparse
import copy
import csv
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID, uuid5

LOG = logging.getLogger("capcut-handoff")
VERSION = (360000, "195.0.0")
VIDEO_LIMIT = 256 * 1024 * 1024


class CapCutBusy(RuntimeError):
    """Wait until the editor has finished writing its own index."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read_json(path: Path):
    return json.loads(path.read_bytes().decode("utf-8-sig"))


def json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def atomic_write(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        finally:
            file.close()
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def local_id(render_id: UUID, name: str) -> str:
    return str(uuid5(render_id, name)).upper()


def app_running() -> bool:
    command = ["tasklist.exe", "/FI", "IMAGENAME eq CapCut.exe", "/FO", "CSV", "/NH"]
    run = subprocess.run(
        command,
        capture_output=True,
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    rows = csv.reader(io.StringIO(run.stdout.decode("utf-8", errors="replace")))
    return any(row and row[0].casefold() == "capcut.exe" for row in rows)


def validate_template(seed: Path) -> dict:
    content = read_json(seed / "draft_content.json")
    info = read_json(seed / "draft_meta_info.json")
    project = read_json(seed / "Timelines" / "project.json")
    if (content["version"], content["new_version"]) != VERSION:
        raise ValueError("尚未验证当前 CapCut 草稿格式，请用相同版本的一段本地视频刷新模板")
    tracks = [track for track in content["tracks"] if track["type"] == "video"]
    if len(tracks) != 1 or len(tracks[0]["segments"]) != 1:
        raise ValueError("CapCut 模板须有一条只含单个视频的主轨")
    video_track = tracks[0]
    segment = video_track["segments"][0]
    videos = [
        video for video in content["materials"]["videos"] if video["id"] == segment["material_id"]
    ]
    if len(videos) != 1 or content["id"] != project["main_timeline_id"]:
        raise ValueError("未识别 CapCut 模板的主时间线")
    return {
        "content": content,
        "info": info,
        "project": project,
        "track": video_track,
        "video": videos[0],
    }


def project_documents(
    template: dict, job: dict, folder: Path, video_size: int
) -> tuple[dict, dict, dict]:
    render_id = UUID(job["render_task_id"])
    draft_id = local_id(render_id, "draft")
    timeline_id = local_id(render_id, "timeline")
    video_id = local_id(render_id, "video")
    now = time.time_ns() // 1_000
    duration = round(float(job["duration_sec"]) * 1_000_000)
    width, height = int(job["width"]), int(job["height"])
    fps = float(job["fps"])
    if not (0 < duration <= 25 * 60 * 1_000_000 and width > 0 and height > 0 and 0 < fps <= 120):
        raise ValueError("无法识别成片时长或画幅")
    media = (folder / "成片.mp4").as_posix()
    title = f"{str(job['project_title'])[:48]} · 第 {int(job['episode_no'])} 集 · 精剪"
    track = copy.deepcopy(template["track"])
    segment = track["segments"][0]
    media_ref = {
        **template["video"],
        "id": video_id,
        "unique_id": local_id(render_id, "media"),
        "material_name": "成片.mp4",
        "duration": duration,
        "path": media,
        "media_path": "",
        "width": width,
        "height": height,
        "has_audio": True,
    }
    group = {key: [] for key in template["content"]["materials"]}
    group["videos"] = [media_ref]
    references = set(segment["extra_material_refs"])
    copied_refs = {}
    for key in (
        "canvases",
        "placeholder_infos",
        "speeds",
        "sound_channel_mappings",
        "material_colors",
        "vocal_separations",
    ):
        for entry in template["content"]["materials"].get(key, []):
            if entry["id"] in references:
                new_id = local_id(render_id, key)
                copied_refs[entry["id"]] = new_id
                group[key].append({**entry, "id": new_id})
    segment.update(
        id=local_id(render_id, "segment"),
        material_id=video_id,
        source_timerange={"start": 0, "duration": duration},
        target_timerange={"start": 0, "duration": duration},
        extra_material_refs=[
            copied_refs[ref] for ref in segment["extra_material_refs"] if ref in copied_refs
        ],
        keyframe_refs=[],
        common_keyframes=[],
        template_id="",
        group_id="",
        raw_segment_id="",
    )
    track["id"] = local_id(render_id, "track")
    tracks = [track]
    edit_assets = job.get("edit_assets", [])
    if edit_assets:
        track["segments"] = []
        group["videos"] = []
        for kind, label in (("shot", "画面"), ("voice", "对白"), ("bgm", "配乐"), ("sfx", "音效")):
            entries = [entry for entry in edit_assets if entry["kind"] == kind]
            if not entries:
                continue
            editing_track = (
                track
                if kind == "shot"
                else {
                    **track,
                    "id": local_id(render_id, kind),
                    "type": "audio",
                    "segments": [],
                }
            )
            editing_track.update(name=label, is_default_name=False)
            for entry in entries:
                name = edit_filename(entry)
                identity = local_id(render_id, name)
                length = int(entry["duration_us"])
                clip_path = (folder / name).as_posix()
                ref = {
                    "id": identity,
                    "path": clip_path,
                    "duration": length,
                    "local_material_id": "",
                    "name": name,
                    "type": "extract_music",
                    "category_id": "",
                    "category_name": "local",
                    "music_id": "",
                    "wave_points": [],
                }
                if kind == "shot":
                    ref = {
                        **media_ref,
                        "id": identity,
                        "unique_id": local_id(render_id, name + "-media"),
                        "path": clip_path,
                        "duration": length,
                        "material_name": name,
                        "has_audio": False,
                    }
                group.setdefault("videos" if kind == "shot" else "audios", []).append(ref)
                clip = copy.deepcopy(segment)
                clip.update(
                    id=local_id(render_id, name + "-segment"),
                    material_id=identity,
                    source_timerange={"start": 0, "duration": length},
                    target_timerange={"start": int(entry["start_us"]), "duration": length},
                )
                if kind != "shot":
                    clip.update(clip=None, extra_material_refs=[], volume=1.0)
                editing_track["segments"].append(clip)
            if kind != "shot":
                tracks.append(editing_track)
    content = dict(template["content"])
    for key in ("platform", "last_modified_platform"):
        content[key] = {
            field: value
            for field, value in content[key].items()
            if field not in ("device_id", "hard_disk_id", "mac_address")
        }
    content.update(
        id=timeline_id,
        name="",
        duration=duration,
        fps=fps,
        create_time=0,
        update_time=0,
        canvas_config={
            "ratio": "original",
            "width": width,
            "height": height,
            "background": None,
        },
        tracks=tracks,
        materials=group,
        static_cover_image_path="",
        path="",
    )
    info = {}
    for key, value in template["info"].items():
        if key.startswith(
            (
                "cloud_",
                "draft_cloud_",
                "tm_draft_cloud_",
                "pippit_",
                "draft_enterprise_",
                "draft_deeplink_",
            )
        ):
            info[key] = type(value)() if isinstance(value, str | int | dict | list) else None
        elif isinstance(value, str | int | float | bool) or value is None:
            info[key] = value
    clip_info = {
        "id": media_ref["unique_id"],
        "file_Path": media,
        "extra_info": "成片.mp4",
        "metetype": "video",
        "duration": duration,
        "width": width,
        "height": height,
        "type": 0,
        "create_time": now // 1_000_000,
        "import_time": now // 1_000_000,
        "import_time_ms": now,
        "ai_group_type": 0,
        "enter_from": 0,
        "item_source": 1,
        "material_color_tag": "",
        "md5": "",
        "roughcut_time_range": {"start": 0, "duration": duration},
        "sub_time_range": {"start": -1, "duration": -1},
    }
    video_infos = [clip_info]
    if edit_assets:
        video_infos = [
            {
                **clip_info,
                "id": ref["unique_id"],
                "file_Path": ref["path"],
                "extra_info": ref["material_name"],
                "duration": ref["duration"],
                "roughcut_time_range": {"start": 0, "duration": ref["duration"]},
            }
            for ref in group["videos"]
        ]
    info.update(
        draft_id=draft_id,
        draft_name=title,
        draft_root_path=folder.parent.as_posix(),
        draft_fold_path=folder.as_posix(),
        draft_cover="draft_cover.jpg",
        draft_timeline_materials_size_=video_size,
        tm_duration=duration,
        tm_draft_create=now,
        tm_draft_modified=now,
        tm_draft_removed=0,
        draft_need_rename_folder=False,
        draft_materials=[
            {"type": group["type"], "value": video_infos if group["type"] == 0 else []}
            for group in template["info"]["draft_materials"]
        ],
        draft_materials_copied_info=[],
        draft_segment_extra_info=[],
    )
    timeline = dict(template["project"])
    timeline.update(
        id=local_id(render_id, "multi-timeline"),
        main_timeline_id=timeline_id,
        create_time=now // 1_000_000,
        update_time=now // 1_000_000,
        timelines=[
            {
                "id": timeline_id,
                "name": "时间线01",
                "is_marked_delete": False,
                "create_time": now // 1_000_000,
                "update_time": now // 1_000_000,
            }
        ],
    )
    return content, info, timeline


def make_index_entry(example: dict, draft: dict, folder: Path, video_size: int) -> dict:
    entry = {}
    for key, value in example.items():
        entry[key] = draft.get(key, value)
        if key.startswith(("cloud_", "draft_cloud_", "tm_draft_cloud_", "pippit_")):
            entry[key] = type(value)() if isinstance(value, str | int | dict | list) else None
    entry.update(
        draft_cover=(folder / "draft_cover.jpg").as_posix(),
        draft_fold_path=folder.as_posix(),
        draft_json_file=(folder / "draft_content.json").as_posix(),
        draft_timeline_materials_size=video_size,
    )
    return entry


def register(root: Path, template: dict, job: dict, inbox: Path, busy=app_running) -> Path:
    render_id = UUID(job["render_task_id"])
    folder = root / f"drama-{render_id}"
    draft_id = local_id(render_id, "draft")
    index_file = root / "root_meta_info.json"
    before = index_file.read_bytes()
    index = json.loads(before.decode("utf-8-sig"))
    entries = index["all_draft_store"]
    existing = next((entry for entry in entries if entry.get("draft_id") == draft_id), None)
    if existing:
        if folder.is_dir():
            return folder
        raise ValueError("CapCut 索引指向缺失的草稿目录")
    if busy():
        raise CapCutBusy()
    if Path(index["root_path"]).resolve() != root or not isinstance(entries, list):
        raise ValueError("CapCut 正在使用另一个本地草稿目录")
    example = next(
        (entry for entry in entries if entry.get("draft_id") == template["info"]["draft_id"]),
        None,
    )
    if example is None:
        raise ValueError("本机草稿索引中找不到验证用模板")
    video = inbox / "成片.mp4"
    size = video.stat().st_size
    content, info, timeline = project_documents(template, job, folder, size)
    building = root / f".drama-import-{render_id}"
    if not folder.exists():
        building.mkdir(exist_ok=True)
        assets = {
            "draft_content.json": content,
            "draft_meta_info.json": info,
            "Timelines/project.json": timeline,
            f"Timelines/{content['id']}/draft_content.json": content,
            "timeline_layout.json": {
                "dockItems": [
                    {
                        "dockIndex": 0,
                        "ratio": 1,
                        "timelineIds": [content["id"]],
                        "timelineNames": ["时间线01"],
                    }
                ],
                "layoutOrientation": 1,
            },
        }
        for filename, payload in assets.items():
            path = building / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, json_bytes(payload))
        for name in (
            "成片.mp4",
            "字幕.srt",
            "draft_cover.jpg",
            *(edit_filename(asset) for asset in job.get("edit_assets", [])),
        ):
            with (inbox / name).open("rb") as src, (building / name).open("wb") as dst:
                while chunk := src.read(256 * 1024):
                    dst.write(chunk)
        building.rename(folder)
    elif read_json(folder / "draft_meta_info.json").get("draft_id") != draft_id:
        raise ValueError("拒绝覆盖已有 CapCut 草稿")
    if busy() or index_file.read_bytes() != before:
        raise CapCutBusy()
    backup = inbox / "root_meta_before.json"
    if not backup.exists():
        atomic_write(backup, before)
    entries.insert(0, make_index_entry(example, info, folder, size))
    # draft_ids is an app-owned sequence. Draft IDs themselves are UUIDs.
    if isinstance(index.get("draft_ids"), int):
        index["draft_ids"] = max(index["draft_ids"], len(entries))
    atomic_write(index_file, json_bytes(index))
    return folder


class LocalAPI:
    def __init__(self, url: str):
        parts = urlsplit(url)
        if (
            parts.scheme != "http"
            or parts.hostname != "127.0.0.1"
            or parts.username
            or parts.path not in ("", "/")
        ):
            raise ValueError("CapCut 交接 API 必须是本机环回地址")
        self.base = url.rstrip("/") + "/final-review"
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, *, method="GET"):
        return self.opener.open(
            Request(self.base + path, method=method, headers={"Accept": "application/json"}),
            timeout=20,
        )

    def jobs(self):
        with self.request("/capcut/pending") as response:
            return json.load(response)

    def ack(self, render_id: UUID):
        with self.request(f"/capcut/{render_id}/imported", method="POST") as response:
            assert json.load(response)["capcut_imported_at"]

    def download(self, route: str, path: Path, limit: int):
        if path.exists():
            return
        with self.request(route) as response:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                staging = Path(file.name)
                try:
                    size = 0
                    while chunk := response.read(256 * 1024):
                        size += len(chunk)
                        if size > limit:
                            raise ValueError("素材超过交接大小限制")
                        file.write(chunk)
                    file.close()
                    staging.replace(path)
                finally:
                    staging.unlink(missing_ok=True)


def edit_filename(asset: dict) -> str:
    name = asset["name"]
    patterns = {
        "shot": r"shot-\d{4}\.mp4",
        "voice": r"voice-\d{4}\.wav",
        "bgm": r"bgm\.wav",
        "sfx": r"sfx\.wav",
    }
    if not re.fullmatch(patterns[asset["kind"]], name):
        raise ValueError("无效的剪辑素材文件名")
    return name


def tick(api: LocalAPI, root: Path, template: dict, work: Path, ffmpeg: str) -> int:
    count = 0
    for job in api.jobs():
        render_id = UUID(job["render_task_id"])
        inbox = work / "inbox" / str(render_id)
        inbox.mkdir(parents=True, exist_ok=True)
        try:
            api.download(f"/jobs/{render_id}/video", inbox / "成片.mp4", VIDEO_LIMIT)
            api.download(f"/jobs/{render_id}/subtitles", inbox / "字幕.srt", 2 * 1024 * 1024)
            for media in job.get("edit_assets", []):
                api.download(
                    f"/capcut/{render_id}/assets/{int(media['index'])}",
                    inbox / edit_filename(media),
                    VIDEO_LIMIT,
                )
            cover = inbox / "draft_cover.jpg"
            if not cover.exists():
                capture = subprocess.run(
                    [
                        ffmpeg,
                        "-nostdin",
                        "-v",
                        "error",
                        "-i",
                        str(inbox / "成片.mp4"),
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=640:-2",
                        "-f",
                        "image2pipe",
                        "-c:v",
                        "mjpeg",
                        "pipe:1",
                    ],
                    check=True,
                    capture_output=True,
                    timeout=30,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                atomic_write(cover, capture.stdout)
            register(root, template, job, inbox)
        except CapCutBusy:
            return count
        except (OSError, ValueError, subprocess.SubprocessError):
            LOG.exception("CapCut draft remains pending for %s", render_id)
            continue
        api.ack(render_id)
        count += 1
        LOG.info("Registered CapCut draft for %s", render_id)
    return count


def main():
    import msvcrt

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    args.work.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=args.work / "handoff.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )
    root = args.root.resolve(strict=True)
    template = validate_template(args.seed.resolve(strict=True))
    api = LocalAPI(args.api)
    with (args.work / "worker.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return
        while True:
            try:
                tick(api, root, template, args.work, args.ffmpeg)
            except OSError as error:
                LOG.warning("Local CapCut handoff will retry: %s", error)
                if args.once:
                    raise
            if args.once:
                return
            time.sleep(12)


if __name__ == "__main__":
    main()
