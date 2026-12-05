"""Gemini native image generation adapter over REST ``generateContent``.

Endpoint & payload verified against Google AI Gemini API docs (2026-12-03):
- ``POST {base_url}/v1beta/models/{model}:generateContent``
- Auth header: ``x-goog-api-key``
- Reference images passed as ``inlineData`` parts alongside the text prompt
- ``generationConfig``: ``responseModalities: ["IMAGE"]`` + ``imageConfig.aspectRatio``
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

import httpx

from app.providers.image.base import ImageError, ImageRequest, ImageResult
from app.providers.image.png import parse_image_info

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_GEMINI_IMAGE_MODEL = "gemini-2.5-flash-image"


@dataclass(frozen=True)
class GeminiImagePrice:
    input_per_million_usd: float
    output_per_million_usd: float
    fallback_per_image_usd: float


# Paid-tier USD estimates from ai.google.dev/gemini-api/docs/pricing (2026-12-03).
GEMINI_IMAGE_PRICING: dict[str, GeminiImagePrice] = {
    "gemini-2.5-flash-image": GeminiImagePrice(
        input_per_million_usd=0.30,
        output_per_million_usd=30.00,
        fallback_per_image_usd=0.039,
    ),
}
_DEFAULT_PRICE = GEMINI_IMAGE_PRICING[DEFAULT_GEMINI_IMAGE_MODEL]


def estimate_gemini_image_cost(model: str, prompt_tokens: int, output_tokens: int) -> float:
    price = GEMINI_IMAGE_PRICING.get(model, _DEFAULT_PRICE)
    if prompt_tokens <= 0 and output_tokens <= 0:
        return round(price.fallback_per_image_usd, 6)
    input_cost = max(0, prompt_tokens) * price.input_per_million_usd / 1_000_000
    if output_tokens > 0:
        output_cost = output_tokens * price.output_per_million_usd / 1_000_000
    else:
        output_cost = price.fallback_per_image_usd
    return round(input_cost + output_cost, 6)


class GeminiImageProvider:
    name = "gemini"

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        model: str = DEFAULT_GEMINI_IMAGE_MODEL,
        client: httpx.Client | None = None,
        timeout: float = 90.0,
    ) -> None:
        self._api_key = (api_key or "").strip() or None
        self._base_url = base_url.rstrip("/")
        self.model = model
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout, trust_env=False)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def build_payload(self, request: ImageRequest) -> dict:
        parts: list[dict] = []
        for ref in request.ref_images:
            if ref.role == "style":
                hint = (
                    "画风参考图（仅严格复刻此图的 Q 版头身比、线稿、平涂上色与贴纸白边，"
                    f"替换人物造型）：{ref.name}"
                )
            elif ref.role == "base_sprite":
                hint = (
                    "同角色基准立绘参考图（保持姿势、构图与服装完全一致，"
                    f"仅调整表情/口眼差分）：{ref.name}"
                )
            else:
                hint = f"角色参考图（必须严格保持该角色外貌与特征一致）：{ref.name}"
            parts.append({"text": hint})
            parts.append(
                {
                    "inlineData": {
                        "mimeType": ref.content_type,
                        "data": base64.b64encode(ref.data).decode("ascii"),
                    }
                }
            )
        parts.append({"text": request.prompt})
        return {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseModalities": ["IMAGE"],
                "imageConfig": {"aspectRatio": request.aspect_ratio},
            },
        }

    def generate(self, request: ImageRequest) -> ImageResult:
        if not self._api_key:
            raise ImageError("未配置 GEMINI_API_KEY，无法调用 Gemini 生图接口", retryable=False)
        if not request.prompt.strip():
            raise ImageError("生图提示词不能为空", retryable=False)

        url = f"{self._base_url}/v1beta/models/{self.model}:generateContent"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        try:
            response = self._client.post(url, headers=headers, json=self.build_payload(request))
        except httpx.HTTPError as exc:
            raise ImageError(
                f"Gemini 生图网络异常（{type(exc).__name__}）", retryable=True
            ) from None

        if response.status_code != 200:
            retryable = response.status_code == 429 or response.status_code >= 500
            detail = _extract_error_message(response)
            raise ImageError(
                f"Gemini 生图失败（HTTP {response.status_code}）：{detail}",
                retryable=retryable,
                status_code=response.status_code,
            )

        try:
            body = response.json()
        except ValueError:
            raise ImageError("Gemini 返回了非法 JSON", retryable=True) from None

        block_reason = (body.get("promptFeedback") or {}).get("blockReason")
        if block_reason:
            raise ImageError(f"Gemini 拒绝生成（{block_reason}）", retryable=False)

        candidates = body.get("candidates") or []
        if not candidates:
            raise ImageError("Gemini 响应缺少 candidates", retryable=True)
        candidate = candidates[0]
        finish_reason = candidate.get("finishReason")
        if finish_reason in {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION"}:
            raise ImageError(f"Gemini 内容安全拦截（{finish_reason}）", retryable=False)

        inline = _find_inline_image(candidate)
        if inline is None:
            raise ImageError("Gemini 响应未包含图片数据", retryable=True)

        raw_b64 = inline.get("data") or ""
        try:
            image_bytes = base64.b64decode(raw_b64, validate=True)
            content_type, width, height = parse_image_info(image_bytes)
        except ValueError as exc:
            raise ImageError(f"Gemini 返回的图片数据无效：{exc}", retryable=True) from None

        usage = body.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount") or 0)
        output_tokens = int(usage.get("candidatesTokenCount") or 0)
        cost_usd = estimate_gemini_image_cost(self.model, prompt_tokens, output_tokens)
        return ImageResult(
            data=image_bytes,
            content_type=content_type,
            width=width,
            height=height,
            cost_usd=cost_usd,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            model=self.model,
        )


def _find_inline_image(candidate: dict) -> dict | None:
    parts = ((candidate.get("content") or {}).get("parts")) or []
    for part in parts:
        inline = part.get("inlineData") or part.get("inline_data")
        if isinstance(inline, dict) and inline.get("data"):
            return inline
    return None


def _extract_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
        message = (payload.get("error") or {}).get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()[:200]
    except ValueError:
        pass
    return (response.text or "unknown error").strip()[:200]


__all__ = [
    "DEFAULT_GEMINI_BASE_URL",
    "DEFAULT_GEMINI_IMAGE_MODEL",
    "GEMINI_IMAGE_PRICING",
    "GeminiImagePrice",
    "GeminiImageProvider",
    "estimate_gemini_image_cost",
]
