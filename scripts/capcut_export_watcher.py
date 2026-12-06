"""Watch a local CapCut export folder and submit finished MP4 files to final review."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

LOG = logging.getLogger("capcut-export-watcher")
MAX_EXPORT_BYTES = 256 * 1024 * 1024
MIN_EXPORT_BYTES = 10 * 1024
UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
TEMP_SUFFIXES = {".tmp", ".part", ".crdownload", ".download", ".partial"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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


def load_state(path: Path) -> dict:
    if not path.exists():
        return {"submitted": {}, "tracking": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("submitted", {})
            data.setdefault("tracking", {})
            return data
    except (OSError, ValueError):
        LOG.warning("Ignoring unreadable watcher state at %s", path)
    return {"submitted": {}, "tracking": {}}


def save_state(path: Path, state: dict) -> None:
    payload = json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
    atomic_write(path, payload)


def is_valid_mp4_header(path: Path) -> bool:
    try:
        with path.open("rb") as file:
            head = file.read(32)
    except OSError:
        return False
    return len(head) >= 12 and b"ftyp" in head[:32]


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def is_eligible_job(job: dict) -> bool:
    status = job.get("status")
    if status == "awaiting_edit":
        return True
    return bool(
        status == "changes_requested"
        and job.get("source_render_task_id")
        and not job.get("edited_render_id")
    )


def match_target_job(filename: str, jobs: list[dict], preferred_id: str | None = None) -> dict | None:
    eligible = [job for job in jobs if is_eligible_job(job)]
    if not eligible:
        return None
    if preferred_id:
        for job in eligible:
            if str(job.get("render_task_id")).lower() == preferred_id.lower():
                return job
        return None

    # 1. Explicit UUID in filename
    for match in UUID_RE.findall(filename):
        target = match.lower()
        for job in eligible:
            if str(job.get("render_task_id")).lower() == target:
                return job

    # 2. Unique project_title match (CapCut defaults export filename to draft title)
    stem = Path(filename).stem
    title_matches = [
        job
        for job in eligible
        if job.get("project_title") and str(job["project_title"]) in stem
    ]
    if len(title_matches) == 1:
        return title_matches[0]

    # 3. Fallback when there is exactly one awaiting-edit / revision job
    if len(eligible) == 1:
        return eligible[0]

    return None


class LocalReviewAPI:
    def __init__(self, url: str):
        parts = urlsplit(url)
        if (
            parts.scheme != "http"
            or parts.hostname != "127.0.0.1"
            or parts.username
            or parts.path not in ("", "/")
        ):
            raise ValueError("成片审核 API 必须是本机 127.0.0.1 地址")
        self.root = url.rstrip("/")
        self.base = self.root + "/final-review"
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def review_url(self, render_task_id: str) -> str:
        return f"{self.base}?render_task_id={render_task_id}"

    def list_jobs(self) -> list[dict]:
        req = Request(self.base + "/jobs", method="GET", headers={"Accept": "application/json"})
        with self.opener.open(req, timeout=20) as response:
            return json.load(response)

    def get_job(self, render_task_id: str) -> dict:
        req = Request(
            f"{self.base}/jobs/{render_task_id}",
            method="GET",
            headers={"Accept": "application/json"},
        )
        with self.opener.open(req, timeout=20) as response:
            return json.load(response)

    def upload_export(self, render_task_id: str, mp4_path: Path) -> dict:
        data = mp4_path.read_bytes()
        if len(data) > MAX_EXPORT_BYTES:
            raise ValueError("导出的 MP4 超过 256 MiB 限制")
        req = Request(
            f"{self.base}/capcut/{render_task_id}/export",
            data=data,
            method="POST",
            headers={
                "Content-Type": "video/mp4",
                "Accept": "application/json",
            },
        )
        with self.opener.open(req, timeout=180) as response:
            return json.load(response)


def list_candidate_mp4s(export_dir: Path) -> list[Path]:
    if not export_dir.is_dir():
        return []
    files: list[Path] = []
    for entry in export_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.name.startswith("."):
            continue
        if entry.suffix.lower() in TEMP_SUFFIXES:
            continue
        if entry.suffix.lower() != ".mp4":
            continue
        files.append(entry)
    return sorted(files, key=lambda p: (p.stat().st_mtime_ns, p.name))


def submit_single_file(
    api: LocalReviewAPI,
    mp4_path: Path,
    state: dict,
    *,
    preferred_id: str | None = None,
) -> dict | None:
    stat = mp4_path.stat()
    if stat.st_size < MIN_EXPORT_BYTES:
        LOG.info("Skipping too-small MP4 (%d bytes): %s", stat.st_size, mp4_path.name)
        return None
    if stat.st_size > MAX_EXPORT_BYTES:
        LOG.warning("Skipping oversized MP4 (%d bytes): %s", stat.st_size, mp4_path.name)
        return None
    if not is_valid_mp4_header(mp4_path):
        LOG.info("Waiting for valid MP4 header: %s", mp4_path.name)
        return None

    digest = file_sha256(mp4_path)
    if digest in state["submitted"]:
        return None

    jobs = api.list_jobs()
    target = match_target_job(mp4_path.name, jobs, preferred_id=preferred_id)
    if target is None:
        eligible_ids = [j.get("render_task_id") for j in jobs if is_eligible_job(j)]
        if eligible_ids:
            LOG.warning(
                "Could not uniquely match %s to eligible jobs %s; include task UUID or project title in filename",
                mp4_path.name,
                eligible_ids,
            )
        return None

    source_id = str(target["render_task_id"])
    LOG.info("Submitting CapCut export %s for task %s ...", mp4_path, source_id)
    result = api.upload_export(source_id, mp4_path)
    edited_id = str(result["render_task_id"])
    review_url = api.review_url(edited_id)
    record = {
        "file": str(mp4_path),
        "filename": mp4_path.name,
        "sha256": digest,
        "size_bytes": stat.st_size,
        "source_render_task_id": source_id,
        "edited_render_task_id": edited_id,
        "project_title": target.get("project_title", ""),
        "episode_no": target.get("episode_no"),
        "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "review_url": review_url,
    }
    state["submitted"][digest] = record
    state["tracking"][edited_id] = {
        "status": result.get("status", "queued"),
        "review_url": review_url,
        "file": str(mp4_path),
        "source_render_task_id": source_id,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    LOG.info(
        "Submitted %s -> edited task %s (status=%s) | %s",
        mp4_path.name,
        edited_id,
        result.get("status"),
        review_url,
    )
    return record


def poll_tracking(api: LocalReviewAPI, state: dict) -> bool:
    changed = False
    for edited_id, info in list(state["tracking"].items()):
        if info.get("status") in ("awaiting_human", "approved", "changes_requested", "failed"):
            continue
        try:
            job = api.get_job(edited_id)
        except (OSError, HTTPError, ValueError) as exc:
            LOG.warning("Failed to poll edited task %s: %s", edited_id, exc)
            continue
        new_status = job.get("status")
        if new_status != info.get("status"):
            info["status"] = new_status
            info["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            if job.get("report"):
                info["summary"] = job["report"].get("summary", "")
                info["findings_count"] = len(job["report"].get("findings") or [])
            if job.get("error_code"):
                info["error_code"] = job["error_code"]
            changed = True
            LOG.info(
                "Gemini review update for %s: status=%s | %s",
                edited_id,
                new_status,
                info["review_url"],
            )
    return changed


def scan_once(
    api: LocalReviewAPI,
    export_dir: Path,
    state_path: Path,
    seen: dict[Path, tuple[int, int, float]],
    *,
    settle_sec: float = 3.0,
    preferred_id: str | None = None,
    now_fn=time.monotonic,
) -> list[dict]:
    state = load_state(state_path)
    submitted_now: list[dict] = []
    candidates = list_candidate_mp4s(export_dir)
    active_paths = set(candidates)

    for stale in list(seen):
        if stale not in active_paths:
            seen.pop(stale, None)

    now = now_fn()
    for path in candidates:
        try:
            stat = path.stat()
        except OSError:
            continue
        sig = (stat.st_size, stat.st_mtime_ns)
        prev = seen.get(path)
        if prev is None or (prev[0], prev[1]) != sig:
            seen[path] = (stat.st_size, stat.st_mtime_ns, now)
            continue
        if now - prev[2] < settle_sec:
            continue
        try:
            record = submit_single_file(api, path, state, preferred_id=preferred_id)
        except HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                pass
            LOG.error("HTTP %s uploading %s: %s", exc.code, path.name, body)
            continue
        except (OSError, ValueError) as exc:
            LOG.error("Failed uploading %s: %s", path.name, exc)
            continue
        if record is not None:
            submitted_now.append(record)
            save_state(state_path, state)

    if poll_tracking(api, state):
        save_state(state_path, state)
    return submitted_now


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--export-dir",
        type=Path,
        default=Path.home() / "Videos" / "AI短剧导出",
        help="CapCut local export directory to watch for finished MP4 files.",
    )
    parser.add_argument(
        "--work",
        type=Path,
        default=Path.home() / ".gemini" / "antigravity" / "scratch" / "capcut-export-work",
        help="Working directory for watcher logs, lock, and submission state.",
    )
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--render-task-id", default=None, help="Optional target render_task_id UUID.")
    parser.add_argument("--interval", type=float, default=3.0, help="Polling interval in seconds.")
    parser.add_argument("--settle-sec", type=float, default=3.0, help="File stability wait seconds.")
    parser.add_argument("--once", action="store_true", help="Run a single scan pass and exit.")
    parser.add_argument(
        "--submit-file",
        type=Path,
        default=None,
        help="Immediately submit one specific MP4 file and exit.",
    )
    args = parser.parse_args()

    if args.render_task_id:
        UUID(args.render_task_id)

    args.export_dir.mkdir(parents=True, exist_ok=True)
    args.work.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(args.work / "export_watcher.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )

    api = LocalReviewAPI(args.api)
    state_path = args.work / "export_watcher_state.json"

    if args.submit_file is not None:
        state = load_state(state_path)
        record = submit_single_file(
            api,
            args.submit_file.resolve(strict=True),
            state,
            preferred_id=args.render_task_id,
        )
        if record is not None:
            save_state(state_path, state)
            print(json.dumps(record, ensure_ascii=False, indent=2))
        else:
            LOG.info("No upload performed for %s", args.submit_file)
        return

    lock_file = (args.work / "export_watcher.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                LOG.info("Another CapCut export watcher instance is already running.")
                return

        LOG.info(
            "Watching CapCut export dir %s -> %s (settle=%.1fs)",
            args.export_dir,
            args.api,
            args.settle_sec,
        )
        seen: dict[Path, tuple[int, int, float]] = {}
        while True:
            try:
                scan_once(
                    api,
                    args.export_dir,
                    state_path,
                    seen,
                    settle_sec=args.settle_sec,
                    preferred_id=args.render_task_id,
                )
            except Exception:
                LOG.exception("Export watcher pass failed; will retry")
                if args.once:
                    raise
            if args.once:
                return
            time.sleep(args.interval)
    finally:
        lock_file.close()


if __name__ == "__main__":
    main()
