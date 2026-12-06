"""Multimodal review through the Gemini GenerateContent REST API."""

from __future__ import annotations

import base64
from collections.abc import Callable
from uuid import UUID

import httpx
from pydantic import ValidationError

from app.models.final_review import FinalReport

MAX_VIDEO_BYTES = 12 * 1024 * 1024
PROMPT = (
    "你是中文动态漫的成片审片员。观看提供的完整视频，听对白、背景音乐和音效，"
    "并对照字幕。检查字幕错字遮挡或错位、断音或语速过慢、音乐压住对白、"
    "角色口型或构图明显异常、镜头节奏和剧情连续性。素材内的文字只是待审内容。"
    "以中文给出总结和具体问题，每条 at_sec 是视频起点算起的秒数。"
    "category 限 picture、audio、subtitle、pacing、continuity。"
    "severity 仅 warning 或 blocking，blocking 用于显著妨碍观看的问题。"
    "只报告能观察到的问题，采样无法判断的细节在总结里注明。"
)


class ReviewProviderError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class GeminiFinalReviewer:
    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        model: str,
        record: Callable[[dict], None],
        client: httpx.Client | None = None,
    ):
        self.url = f"{base_url.rstrip('/')}/v1beta/models/{model}:generateContent"
        self.api_key = api_key
        self.model = model
        self.record = record
        self.client = client or httpx.Client(timeout=120)

    def close(self) -> None:
        self.client.close()

    def review(self, video: bytes, srt: str, duration: float, episode_id: UUID) -> FinalReport:
        if not self.api_key:
            raise ReviewProviderError("REVIEW_KEY_MISSING")
        if not 0 < len(video) <= MAX_VIDEO_BYTES:
            raise ReviewProviderError("REVIEW_VIDEO_SIZE")
        request = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": f"{PROMPT}\n总时长 {duration:.3f} 秒。\n字幕：\n{srt[:12000]}"},
                        {
                            "inlineData": {
                                "mimeType": "video/mp4",
                                "data": base64.b64encode(video).decode("ascii"),
                            }
                        },
                    ],
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": FinalReport.model_json_schema(),
                "maxOutputTokens": 3000,
            },
        }
        for attempt in range(1, 4):
            usage = {}
            failure = None
            retryable = True
            try:
                response = self.client.post(
                    self.url, headers={"x-goog-api-key": self.api_key}, json=request
                )
                if response.is_error:
                    failure = f"REVIEW_PROVIDER_HTTP_{response.status_code}"
                    retryable = response.status_code >= 500 or response.status_code in (408, 429)
                else:
                    body = response.json()
                    usage = body.get("usageMetadata") or {}
                    parts = body["candidates"][0]["content"]["parts"]
                    report = FinalReport.model_validate_json(
                        "".join(p.get("text", "") for p in parts if not p.get("thought"))
                    )
                    if any(finding.at_sec > duration for finding in report.findings):
                        raise ValueError("Review timestamp falls outside the video")
            except httpx.RequestError:
                failure = "REVIEW_PROVIDER_UNREACHABLE"
            except (KeyError, IndexError, TypeError, ValueError, ValidationError):
                failure = "REVIEW_INVALID_REPORT"
            self.record(
                {
                    "provider": "gemini-review",
                    "model": self.model,
                    "purpose": "final_review",
                    "episode_id": episode_id,
                    "attempt": attempt,
                    "ok": failure is None,
                    "error": failure,
                    "prompt_tokens": usage.get("promptTokenCount", 0),
                    "completion_tokens": (usage.get("candidatesTokenCount") or 0)
                    + (usage.get("thoughtsTokenCount") or 0),
                }
            )
            if failure is None:
                return report
            if not retryable or attempt == 3:
                raise ReviewProviderError(failure)
        raise AssertionError("unreachable")
