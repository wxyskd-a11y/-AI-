"""Gemini text adapter (Google Generative Language ``generateContent`` REST API).

Used for dialogue/script generation (e.g. DeepSeek plans the plot outline and
storyboard while Gemini writes vivid character dialogue). Confirmed against the
live ``/v1beta/models`` endpoint on 2026-12-06:

* Endpoint: ``POST {base_url}/v1beta/models/{model}:generateContent``
* Auth header: ``x-goog-api-key: $GEMINI_API_KEY``
* JSON mode: ``generationConfig.responseMimeType = "application/json"``
* Thinking models (e.g. ``gemini-3.1-pro-preview`` / ``gemini-3.5-flash``) may
  emit ``{"thought": true, ...}`` parts and ``usageMetadata.thoughtsTokenCount``;
  thought parts are filtered out before JSON extraction, and thought tokens are
  counted in completion token accounting.
"""

from __future__ import annotations

import os
import time
from decimal import Decimal
from typing import Any

import httpx

from app.providers.llm.base import (
    CompletionRaw,
    LLMProvider,
    LLMResponseError,
    LLMTransportError,
    Usage,
)

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_MODEL = "gemini-3.1-pro-preview"
DEFAULT_TIMEOUT = 240.0

#: HTTP statuses where retrying the same request cannot help.
NON_RETRYABLE_STATUS = frozenset({400, 401, 402, 403, 404, 422})

#: Approximate USD per 1M tokens ``(input_usd, output_usd)`` for cost_estimate.
_GEMINI_USD_PER_MTOK: dict[str, tuple[Decimal, Decimal]] = {
    "gemini-3.1-pro-preview": (Decimal("2.00"), Decimal("12.00")),
    "gemini-3.5-flash": (Decimal("0.30"), Decimal("2.50")),
    "gemini-3.5-flash-lite": (Decimal("0.10"), Decimal("0.40")),
    "gemini-2.5-pro": (Decimal("1.25"), Decimal("10.00")),
    "gemini-2.5-flash": (Decimal("0.30"), Decimal("2.50")),
}
_DEFAULT_USD_PER_MTOK = (Decimal("2.00"), Decimal("12.00"))


class GeminiLLMProvider(LLMProvider):
    name = "gemini"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        call_logger=None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        usd_cny_rate: float = 7.2,
    ) -> None:
        super().__init__(call_logger=call_logger)
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY") or ""
        self.base_url = (
            base_url or os.environ.get("GEMINI_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.model = (model or os.environ.get("GEMINI_TEXT_MODEL") or DEFAULT_MODEL).strip()
        self.transport = transport
        self.timeout = timeout
        self.usd_cny_rate = usd_cny_rate

    # -- LLMProvider hooks -------------------------------------------------- #

    def _complete(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
        purpose: str,
        timeout: float,
    ) -> CompletionRaw:
        del purpose
        if not self.api_key:
            error = LLMTransportError("未配置 GEMINI_API_KEY，无法调用 Gemini 文本模型")
            error.retryable = False  # type: ignore[misc]
            raise error

        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = (msg.get("role") or "user").strip().lower()
            text = msg.get("content") or ""
            if role == "system":
                if text:
                    system_parts.append({"text": text})
                continue
            gemini_role = "model" if role == "assistant" else "user"
            contents.append({"role": gemini_role, "parts": [{"text": text}]})

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
                "responseMimeType": "application/json",
            },
        }
        if system_parts:
            body["systemInstruction"] = {"parts": system_parts}

        url = f"{self.base_url}/v1beta/models/{self.model}:generateContent"
        headers = {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }
        started = time.perf_counter()
        try:
            with httpx.Client(timeout=timeout, transport=self.transport) as client:
                response = client.post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise LLMTransportError(f"Gemini 网络错误：{exc}") from exc

        latency_ms = int((time.perf_counter() - started) * 1000)
        if response.status_code in NON_RETRYABLE_STATUS:
            error = LLMTransportError(
                f"Gemini 拒绝请求（HTTP {response.status_code}）：{_snippet(response)}",
                http_status=response.status_code,
            )
            error.retryable = False  # type: ignore[misc]
            raise error
        if response.status_code >= 400:
            raise LLMTransportError(
                f"Gemini 返回 HTTP {response.status_code}：{_snippet(response)}",
                http_status=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise LLMResponseError(
                "Gemini 返回的不是 JSON 响应体", http_status=response.status_code
            ) from exc

        candidates = payload.get("candidates") or []
        if not candidates:
            raise LLMResponseError("Gemini 响应缺少 candidates", http_status=response.status_code)
        cand = candidates[0]
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(
            str(part.get("text") or "") for part in parts if not part.get("thought")
        ).strip()
        if not text:
            raise LLMResponseError(
                f"Gemini 返回空内容（finishReason={cand.get('finishReason')}）",
                http_status=response.status_code,
            )

        raw_usage = payload.get("usageMetadata") or {}
        prompt_tokens = int(raw_usage.get("promptTokenCount") or 0)
        cached_tokens = int(raw_usage.get("cachedContentTokenCount") or 0)
        thoughts_tokens = int(raw_usage.get("thoughtsTokenCount") or 0)
        candidates_tokens = int(raw_usage.get("candidatesTokenCount") or 0)
        completion_tokens = candidates_tokens + thoughts_tokens
        normalized_usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "prompt_cache_hit_tokens": cached_tokens,
            "prompt_cache_miss_tokens": max(prompt_tokens - cached_tokens, 0),
            "reasoning_tokens": thoughts_tokens,
        }

        return CompletionRaw(
            text=text,
            usage=normalized_usage,
            http_status=response.status_code,
            latency_ms=latency_ms,
            request_payload=body,
            response_payload=payload,
        )

    # -- token accounting --------------------------------------------------- #

    def _cost_cny(self, payload: dict[str, Any]) -> Decimal:
        in_price, out_price = _GEMINI_USD_PER_MTOK.get(self.model, _DEFAULT_USD_PER_MTOK)
        prompt = Decimal(int(payload.get("prompt_tokens") or 0))
        completion = Decimal(int(payload.get("completion_tokens") or 0))
        million = Decimal(1_000_000)
        usd = (prompt * in_price + completion * out_price) / million
        rate = Decimal(str(self.usd_cny_rate)) if self.usd_cny_rate > 0 else Decimal("7.2")
        return (usd * rate).quantize(Decimal("0.000001"))

    def _enrich_usage(self, usage: Usage, payload: dict[str, Any]) -> None:
        prompt = int(payload.get("prompt_tokens") or 0)
        hit = int(payload.get("prompt_cache_hit_tokens") or 0)
        miss = int(payload.get("prompt_cache_miss_tokens") or max(prompt - hit, 0))
        completion = int(payload.get("completion_tokens") or 0)
        reasoning = int(payload.get("reasoning_tokens") or 0)
        cost_cny = self._cost_cny(payload)
        usage.add(
            prompt_tokens=prompt,
            completion_tokens=completion,
            cache_hit_tokens=hit,
            cache_miss_tokens=miss,
            reasoning_tokens=reasoning,
            cost_cny=cost_cny,
            peak=False,
            model=self.model,
        )


def _snippet(response: httpx.Response, limit: int = 200) -> str:
    text = (response.text or "").strip().replace("\n", " ")
    return text[:limit]


__all__ = ["DEFAULT_BASE_URL", "DEFAULT_MODEL", "GeminiLLMProvider"]
