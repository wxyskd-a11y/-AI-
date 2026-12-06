"""Prepare recent meme evidence and source project backgrounds from PRTS Wiki."""

from __future__ import annotations

import argparse
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

RANK_HOST = "www.geng8.com"
RANK_PATH = "/rank/day/"
PRTS_HOST = "media.prts.wiki"
MAX_IMAGE_SIZE = 12 * 1024 * 1024
SCRIPT_BLOCK = re.compile(r'<script type="application/ld\+json">([^<]+)</script>')


def read_rank(markup: str, observed_date: date) -> list[dict]:
    expected_path = f"{RANK_PATH}{observed_date.isoformat()}/"
    for block in SCRIPT_BLOCK.findall(markup):
        root = json.loads(block)
        for page in root.get("@graph", []):
            url = urlsplit(page.get("url", ""))
            if url.hostname != RANK_HOST or url.path != expected_path:
                continue
            rows = page.get("mainEntity", {}).get("itemListElement", [])
            candidates = []
            for row in rows:
                entry = row.get("item", row)
                link = urlsplit(entry.get("url", entry.get("@id", "")))
                name = entry.get("name", row.get("name", ""))
                position = row.get("position")
                if (
                    link.scheme == "https"
                    and link.hostname == RANK_HOST
                    and link.path.startswith("/word/")
                    and name
                    and isinstance(position, int)
                ):
                    candidates.append(
                        {
                            "term": name,
                            "rank": position,
                            "observed_on": observed_date.isoformat(),
                            "ranking_url": url.geturl(),
                            "entry_url": link.geturl(),
                        }
                    )
            if candidates:
                return candidates
    return []


def recent_trends(client: httpx.Client, as_of: date) -> list[dict]:
    for offset in range(3):
        day = as_of - timedelta(days=offset)
        response = client.get(f"https://{RANK_HOST}{RANK_PATH}{day.isoformat()}/")
        if response.status_code == 404:
            continue
        response.raise_for_status()
        candidates = read_rank(response.text, day)
        if candidates:
            return candidates
    raise RuntimeError("最近三天的热梗榜均无可核对数据")


def download_background(client: httpx.Client, url: str) -> tuple[bytes, str]:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != PRTS_HOST
        or parts.query
        or not re.fullmatch(
            r"/[0-9a-f]/[0-9a-f]{2}/Avg_bg_[A-Za-z0-9_]+\.png", parts.path
        )
    ):
        raise ValueError(f"背景必须使用 PRTS 剧情原图链接：{url}")
    with client.stream("GET", url) as response:
        response.raise_for_status()
        chunks = bytearray()
        for chunk in response.iter_bytes():
            chunks.extend(chunk)
            if len(chunks) > MAX_IMAGE_SIZE:
                raise ValueError(f"PRTS 背景超过 12 MiB：{url}")
    if not chunks.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(f"PRTS 服务未返回 PNG：{url}")
    return bytes(chunks), "image/png"


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    trends = actions.add_parser("trends")
    trends.add_argument("output", type=Path)
    trends.add_argument("--date", type=date.fromisoformat, default=None)
    backgrounds = actions.add_parser("backgrounds")
    backgrounds.add_argument("manifest", type=Path)
    backgrounds.add_argument("output", type=Path)
    args = cli.parse_args()
    with httpx.Client(
        timeout=24, follow_redirects=False, headers={"User-Agent": "Mozilla/5.0"}
    ) as client:
        if args.action == "trends":
            day = args.date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
            args.output.write_text(
                json.dumps(recent_trends(client, day), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        else:
            args.output.mkdir(parents=True, exist_ok=True)
            for key, entry in json.loads(
                args.manifest.read_text(encoding="utf-8-sig")
            ).items():
                if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", key):
                    raise ValueError(f"无效背景编号：{key}")
                source = entry["url"]
                data, _ = download_background(client, source)
                (args.output / f"bg_{key}.png").write_bytes(data)
