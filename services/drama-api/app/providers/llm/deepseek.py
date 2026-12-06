"""DeepSeek adapter (OpenAI-compatible chat completions).

Confirmed against the official docs on 2026-12-03 (see docs/spec.md):

* base URL ``https://api.deepseek.com`` (``/v1`` is optional), endpoint
  ``POST /chat/completions``, ``Authorization: Bearer $DEEPSEEK_API_KEY``.
* JSON mode is ``response_format={"type": "json_object"}``; the prompt must
  contain the word ``json`` and an example, otherwise the API rejects it.
* ``usage`` reports ``prompt_tokens``, ``completion_tokens``,
  ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens`` and
  ``completion_tokens_details.reasoning_tokens``.
* When the model fails to emit JSON the API blanks the content out (content
  becomes whitespace while ``finish_reason`` stays ``stop``), so empty content
  has to be treated as a retryable response error.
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
from app.providers.llm.pricing import DEFAULT_MODEL, estimate_cost_cny, normalize_model

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_TIMEOUT = 240.0

#: HTTP statuses where retrying the same request cannot help.
NON_RETRYABLE_STATUS = frozenset({400, 401, 402, 403, 404, 422})


class DeepSeekProvider(LLMProvider):
    name = "deepseek"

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
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY") or ""
        self.base_url = (
            base_url or os.environ.get("DEEPSEEK_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.model = normalize_model(model or os.environ.get("DEEPSEEK_MODEL") or DEFAULT_MODEL)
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
            error = LLMTransportError("未配置 DEEPSEEK_API_KEY，无法调用 DeepSeek")
            error.retryable = False  # type: ignore[misc]
            raise error

        body = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
            "response_format": {"type": "json_object"},
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        started = time.perf_counter()
        try:
            with httpx.Client(timeout=timeout, transport=self.transport) as client:
                response = client.post(
                    f"{self.base_url}/chat/completions", json=body, headers=headers
                )
        except httpx.HTTPError as exc:  # network layer
            raise LLMTransportError(f"DeepSeek 网络错误：{exc}") from exc

        latency_ms = int((time.perf_counter() - started) * 1000)
        if response.status_code in NON_RETRYABLE_STATUS:
            error = LLMTransportError(
                f"DeepSeek 拒绝请求（HTTP {response.status_code}）：{_snippet(response)}",
                http_status=response.status_code,
            )
            error.retryable = False  # type: ignore[misc]
            raise error
        if response.status_code >= 400:
            raise LLMTransportError(
                f"DeepSeek 返回 HTTP {response.status_code}：{_snippet(response)}",
                http_status=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise LLMResponseError(
                "DeepSeek 返回的不是 JSON 响应体", http_status=response.status_code
            ) from exc

        choices = payload.get("choices") or []
        if not choices:
            raise LLMResponseError("DeepSeek 响应缺少 choices", http_status=response.status_code)
        choice = choices[0]
        message = choice.get("message") or {}
        content = message.get("content") or ""
        if not str(content).strip():
            raise LLMResponseError(
                f"DeepSeek 返回空内容（finish_reason={choice.get('finish_reason')}）",
                http_status=response.status_code,
            )

        return CompletionRaw(
            text=str(content),
            usage=payload.get("usage") or {},
            http_status=response.status_code,
            latency_ms=latency_ms,
            request_payload=body,
            response_payload=payload,
        )

    # -- token accounting --------------------------------------------------- #

    @staticmethod
    def _split_tokens(payload: dict[str, Any]) -> tuple[int, int, int, int]:
        prompt = int(payload.get("prompt_tokens", 0) or 0)
        completion = int(payload.get("completion_tokens", 0) or 0)
        hit = payload.get("prompt_cache_hit_tokens")
        if hit is None:
            details = payload.get("prompt_tokens_details") or {}
            hit = details.get("cached_tokens", 0)
        hit = int(hit or 0)
        miss = payload.get("prompt_cache_miss_tokens")
        if miss is None:
            miss = max(prompt - hit, 0)
        reasoning = int(
            (payload.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
        )
        return hit, int(miss or 0), completion, reasoning

    def _cost_cny(self, payload: dict[str, Any]) -> Decimal:
        hit, miss, completion, _ = self._split_tokens(payload)
        cost, _peak = estimate_cost_cny(
            self.model, cache_hit_tokens=hit, cache_miss_tokens=miss, completion_tokens=completion
        )
        return cost

    def _enrich_usage(self, usage: Usage, payload: dict[str, Any]) -> None:
        hit, miss, completion, reasoning = self._split_tokens(payload)
        cost, peak = estimate_cost_cny(
            self.model, cache_hit_tokens=hit, cache_miss_tokens=miss, completion_tokens=completion
        )
        usage.add(
            prompt_tokens=hit + miss,
            completion_tokens=completion,
            cache_hit_tokens=hit,
            cache_miss_tokens=miss,
            reasoning_tokens=reasoning,
            cost_cny=cost,
            peak=peak,
            model=self.model,
        )


def _snippet(response: httpx.Response, limit: int = 200) -> str:
    text = (response.text or "").strip().replace("\n", " ")
    return text[:limit]
