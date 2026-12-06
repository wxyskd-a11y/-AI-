import importlib.util
import json
from datetime import date
from pathlib import Path

import httpx
import pytest

path = Path(__file__).resolve().parents[3] / "scripts" / "fan_skit_sources.py"
spec = importlib.util.spec_from_file_location("fan_skit_sources", path)
sources = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sources)


def rank_markup(day):
    identity = f"https://www.geng8.com/rank/day/{day}/"
    page = {
        "url": identity,
        "mainEntity": {
            "itemListElement": [
                {
                    "position": 1,
                    "item": {"name": "本周用语", "url": "https://www.geng8.com/word/new.html"},
                },
                {
                    "position": 2,
                    "item": {"name": "外站条目", "url": "https://example.org/word/old.html"},
                },
            ]
        },
    }
    return '<script type="application/ld+json">' + json.dumps({"@graph": [page]}) + "</script>"


def test_trends_fresh_archive_and_date_validation():
    seen = []

    def respond(request):
        day = request.url.path.rstrip("/").split("/")[-1]
        seen.append(day)
        return (
            httpx.Response(404)
            if day == "2026-12-05"
            else httpx.Response(200, text=rank_markup("2026-12-04"))
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        rows = sources.recent_trends(client, date(2026, 12, 5))
    assert seen == ["2026-12-05", "2026-12-04"]
    assert [(row["term"], row["observed_on"]) for row in rows] == [("本周用语", "2026-12-04")]
    assert sources.read_rank(rank_markup("2026-11-20"), date(2026, 12, 5)) == []


def test_backgrounds_require_a_prts_original_png():
    data = b"\x89PNG\r\n\x1a\nimage"
    url = "https://media.prts.wiki/b/bf/Avg_bg_bg_lungmen_m.png"
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=data))
    ) as client:
        assert sources.download_background(client, url) == (data, "image/png")
        with pytest.raises(ValueError, match="PRTS"):
            sources.download_background(client, url.replace("media.prts.wiki", "example.org"))
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"<html>"))
    ) as client:
        with pytest.raises(ValueError, match="PNG"):
            sources.download_background(client, url)
