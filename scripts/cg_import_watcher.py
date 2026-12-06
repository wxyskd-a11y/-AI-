"""Export ChatGPT Plus CG prompts for an episode and auto-upload saved CG images.

Usage:
    python scripts/cg_import_watcher.py --episode-id <UUID>

Workflow:
    1. Fetches ``GET http://127.0.0.1:8000/episodes/{episode_id}/cg-prompts``.
    2. Writes ``CG_提示词清单.md`` into ``<dir>`` (default:
       ``~/Pictures/AI短剧CG/<episode_id>``) containing ready-to-paste ChatGPT Plus
       prompts, PRTS official sprite reference URLs, and expected filenames
       (e.g. ``shot_05.png``).
    3. Watches ``<dir>`` for newly saved PNG/JPEG/WebP files matching a shot number
       (``shot_05.png``, ``shot-5.jpg``, ``05.png``, ``第5镜.png``) and uploads them
       via ``PUT /episodes/{episode_id}/shots/{shot_no}/image``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

LOG = logging.getLogger("cg-import-watcher")
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
IMAGE_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
TEMP_SUFFIXES = {".tmp", ".part", ".crdownload", ".download", ".partial"}

_SHOT_NO_PATTERNS = (
    re.compile(r"^shot[_\-\s]?0*(\d+)(?:[_\-\s].*)?$", re.IGNORECASE),
    re.compile(r"^第\s*0*(\d+)\s*镜(?:[_\-\s].*)?$"),
    re.compile(r"^0*(\d+)(?:[_\-\s].*)?$"),
)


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


def parse_shot_no(filename: str) -> int | None:
    """Extract a positive shot number from a CG filename (e.g. ``shot_05.png`` -> 5)."""
    path = Path(filename)
    if path.suffix.lower() not in IMAGE_EXTENSIONS:
        return None
    stem = path.stem.strip()
    for pattern in _SHOT_NO_PATTERNS:
        match = pattern.match(stem)
        if match:
            value = int(match.group(1))
            if value > 0:
                return value
    return None


def detect_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def load_state(path: Path) -> dict:
    if not path.exists():
        return {"uploaded": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("uploaded", {})
            return data
    except (OSError, ValueError):
        LOG.warning("Ignoring unreadable watcher state at %s", path)
    return {"uploaded": {}}


def save_state(path: Path, state: dict) -> None:
    atomic_write(path, json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"))


class LocalDramaAPI:
    def __init__(self, url: str) -> None:
        parts = urlsplit(url)
        if (
            parts.scheme != "http"
            or parts.hostname != "127.0.0.1"
            or parts.username
            or parts.path not in ("", "/")
        ):
            raise ValueError("Drama API 地址必须是本机 http://127.0.0.1:<port>")
        self.root = url.rstrip("/")
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def get_cg_prompts(self, episode_id: str, *, include_all: bool = False) -> dict:
        query = f"?{urlencode({'include_all': 'true'})}" if include_all else ""
        url = f"{self.root}/episodes/{episode_id}/cg-prompts{query}"
        req = Request(url, method="GET", headers={"Accept": "application/json"})
        with self.opener.open(req, timeout=20) as response:
            return json.load(response)

    def upload_shot_image(
        self,
        episode_id: str,
        shot_no: int,
        data: bytes,
        *,
        content_type: str,
        source: str = "chatgpt_plus",
    ) -> dict:
        url = f"{self.root}/episodes/{episode_id}/shots/{shot_no}/image"
        body = json.dumps(
            {
                "image_base64": base64.b64encode(data).decode("ascii"),
                "content_type": content_type,
                "source": source,
            }
        ).encode("utf-8")
        req = Request(
            url,
            data=body,
            method="PUT",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        with self.opener.open(req, timeout=60) as response:
            return json.load(response)


def render_prompt_markdown(pack: dict, target_dir: Path) -> str:
    title = pack.get("drama_title", "未命名")
    ep_no = pack.get("episode_no", 1)
    ratio = pack.get("aspect_ratio", "16:9")
    res = pack.get("output_resolution", "1080p")
    total_cg = pack.get("cg_shot_count", 0)
    done_cg = pack.get("completed_cg_count", 0)
    lines = [
        f"# 《{title}》第 {ep_no} 集 — ChatGPT Plus CG 绘画清单",
        "",
        f"- **Episode ID**: `{pack['episode_id']}`",
        f"- **画幅 / 分辨率**: `{ratio}` / `{res}`",
        f"- **重点 CG 数量**: {total_cg} 张（已完成 {done_cg} 张）",
        f"- **保存目录**: `{target_dir}`",
        "",
        "## 使用步骤",
        "1. 打开 ChatGPT Plus，逐个复制下方每个镜头的「可直接粘贴提示词」"
        "（可顺手附上对应干员 PRTS 参考图）。",
        "2. 生成满意后，直接右键另存为到本目录，"
        "文件名按下方 **保存文件名**（例如 `shot_05.png`）。",
        "3. `cg_import_watcher.py` 会自动检测文件稳定并上传绑定到对应分镜，无需手动调接口。",
        "",
    ]
    shots = pack.get("shots") or []
    if not shots:
        lines.append(
            "> 本集没有 `full_image` 重点 CG 镜头"
            "（全部镜头将使用 PRTS 官方立绘 + AVG 背景分层合成）。"
        )
        lines.append("")
        return "\n".join(lines)

    for shot in shots:
        status_tag = "已完成" if shot.get("has_image") else "待绘制"
        scene = shot.get("scene", "")
        shot_size = shot.get("shot_size", "")
        importance = shot.get("importance", "")
        lines.extend(
            [
                "---",
                f"## 第 {shot['shot_no']} 镜 · `{shot['suggested_filename']}`（{status_tag}）",
                "",
                f"- **场景 / 景别**: {scene} / `{shot_size}`（importance=`{importance}`）",
            ]
        )
        if shot.get("dialogue_summary"):
            lines.append(f"- **本镜台词参考（不要画进图里）**: {shot['dialogue_summary']}")
        refs = shot.get("ref_characters") or []
        if refs:
            lines.append("- **参考角色与官方立绘链接**:")
            for ref in refs:
                src = ref.get("source_url")
                if src:
                    lines.append(f"  - {ref['name']}：{src}")
                else:
                    lines.append(f"  - {ref['name']}（无 PRTS 链接，请按外貌锚点绘制）")
        lines.extend(
            [
                "",
                "### 可直接粘贴到 ChatGPT Plus 的提示词",
                "```text",
                shot.get("chatgpt_prompt", ""),
                "```",
                "",
            ]
        )
    return "\n".join(lines)


def export_prompt_sheet(
    api: LocalDramaAPI, episode_id: str, target_dir: Path, *, include_all: bool = False
) -> tuple[dict, Path]:
    pack = api.get_cg_prompts(episode_id, include_all=include_all)
    target_dir.mkdir(parents=True, exist_ok=True)
    sheet_path = target_dir / "CG_提示词清单.md"
    atomic_write(sheet_path, render_prompt_markdown(pack, target_dir).encode("utf-8"))
    return pack, sheet_path


def scan_once(
    api: LocalDramaAPI,
    episode_id: str,
    watch_dir: Path,
    state: dict,
    *,
    allowed_shots: set[int] | None,
    seen_stats: dict[str, tuple[int, float, float]],
    settle_seconds: float,
    source: str,
    now: float | None = None,
) -> list[dict]:
    """Scan ``watch_dir`` once and upload any settled new/updated CG image files."""
    ts = time.monotonic() if now is None else now
    uploaded_results: list[dict] = []
    if not watch_dir.exists():
        return uploaded_results

    for entry in sorted(watch_dir.iterdir()):
        if not entry.is_file():
            continue
        if entry.name.startswith(".") or entry.suffix.lower() in TEMP_SUFFIXES:
            continue
        shot_no = parse_shot_no(entry.name)
        if shot_no is None:
            continue
        if allowed_shots is not None and shot_no not in allowed_shots:
            continue

        try:
            stat = entry.stat()
        except OSError:
            continue
        if stat.st_size <= 0 or stat.st_size > MAX_UPLOAD_BYTES:
            continue

        key = str(entry)
        prev = seen_stats.get(key)
        if prev is None or prev[0] != stat.st_size or prev[1] != stat.st_mtime:
            seen_stats[key] = (stat.st_size, stat.st_mtime, ts)
            if settle_seconds > 0:
                continue
        elif ts - prev[2] < settle_seconds:
            continue

        sha = file_sha256(entry)
        state_key = f"{episode_id}:{shot_no}"
        if state["uploaded"].get(state_key) == sha:
            continue

        data = entry.read_bytes()
        mime = detect_image_mime(data)
        if mime is None:
            LOG.warning("Skipping %s: unsupported or corrupt image bytes", entry.name)
            continue

        try:
            res = api.upload_shot_image(
                episode_id, shot_no, data, content_type=mime, source=source
            )
        except HTTPError as exc:
            LOG.error(
                "Upload failed for shot %d (%s): HTTP %d %s",
                shot_no,
                entry.name,
                exc.code,
                exc.read().decode("utf-8", errors="replace")[:200],
            )
            continue
        except OSError as exc:
            LOG.error("Upload failed for shot %d (%s): %s", shot_no, entry.name, exc)
            continue

        state["uploaded"][state_key] = sha
        uploaded_results.append(res)
        LOG.info(
            "Uploaded shot %d from %s (%dx%d, %s) -> %s",
            shot_no,
            entry.name,
            res.get("width", 0),
            res.get("height", 0),
            source,
            res.get("image_url", ""),
        )

    return uploaded_results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="导出 ChatGPT Plus CG 提示词清单并监听本地文件夹自动上传绑定分镜"
    )
    parser.add_argument("--episode-id", required=True, help="剧集 UUID")
    parser.add_argument(
        "--api-url",
        default="http://127.0.0.1:8000",
        help="本机 Drama API 地址（仅允许 127.0.0.1）",
    )
    parser.add_argument(
        "--dir",
        default=None,
        help="CG 导出与监听目录（默认 ~/Pictures/AI短剧CG/<episode_id>）",
    )
    parser.add_argument(
        "--include-all",
        action="store_true",
        help="导出全部镜头提示词（默认仅 full_image 重点 CG）",
    )
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="仅导出 CG_提示词清单.md 并退出",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="导出清单并执行一次扫描上传后退出",
    )
    parser.add_argument("--poll-interval", type=float, default=2.0, help="轮询间隔（秒）")
    parser.add_argument("--settle-seconds", type=float, default=1.5, help="文件写入稳定等待（秒）")
    parser.add_argument("--source", default="chatgpt_plus", help="写入资产元数据的来源标记")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = build_parser().parse_args(argv)
    api = LocalDramaAPI(args.api_url)
    target_dir = (
        Path(args.dir)
        if args.dir
        else Path.home() / "Pictures" / "AI短剧CG" / args.episode_id
    )
    pack, sheet_path = export_prompt_sheet(
        api, args.episode_id, target_dir, include_all=args.include_all
    )
    target_shots = {int(s["shot_no"]) for s in (pack.get("shots") or [])}
    LOG.info(
        "已导出 CG 提示词清单：%s（共 %d 个重点 CG 镜头：%s）",
        sheet_path,
        len(target_shots),
        sorted(target_shots),
    )
    if args.export_only:
        return 0

    state_path = target_dir / ".cg-watcher-state.json"
    state = load_state(state_path)
    seen_stats: dict[str, tuple[int, float, float]] = {}

    if args.once:
        uploaded = scan_once(
            api,
            args.episode_id,
            target_dir,
            state,
            allowed_shots=target_shots or None,
            seen_stats=seen_stats,
            settle_seconds=0.0,
            source=args.source,
        )
        if uploaded:
            save_state(state_path, state)
        return 0

    LOG.info("开始监听目录 %s，保存 shot_XX.png 后将自动上传绑定...", target_dir)
    try:
        while True:
            uploaded = scan_once(
                api,
                args.episode_id,
                target_dir,
                state,
                allowed_shots=target_shots or None,
                seen_stats=seen_stats,
                settle_seconds=args.settle_seconds,
                source=args.source,
            )
            if uploaded:
                save_state(state_path, state)
                refreshed = api.get_cg_prompts(args.episode_id, include_all=args.include_all)
                done = int(refreshed.get("completed_cg_count", 0))
                total = int(refreshed.get("cg_shot_count", 0))
                LOG.info("当前 CG 进度：%d / %d", done, total)
                if total > 0 and done >= total:
                    LOG.info("全部重点 CG 已上传绑定完成，可继续提交 /render/episode 渲染！")
            time.sleep(max(0.5, args.poll_interval))
    except KeyboardInterrupt:
        LOG.info("已停止 CG 监听。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
