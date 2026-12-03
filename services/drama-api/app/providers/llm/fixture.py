"""Offline provider that replays recorded DeepSeek responses.

Used by the unit tests and by ``scripts/smoke_m1.py`` in dry-run mode, so the
whole pipeline (prompts, validation, retries, persistence, cost accounting) can
be exercised without a network call or a bill.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.project_config import COMPOSITION, DEFAULT_DURATION_SEC, AspectRatio, shot_count_range
from app.providers.llm.base import (
    CompletionRaw,
    LLMError,
    LLMProvider,
    LLMResponseError,
    Usage,
)
from app.providers.llm.pricing import DEFAULT_MODEL, estimate_cost_cny, normalize_model

FIXTURE_DIR = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "deepseek"


def _content_and_usage(item: Any) -> tuple[str, dict[str, Any]]:
    """Accept a bare JSON string, a dict payload, or a full DeepSeek envelope."""
    if isinstance(item, BaseException):
        raise item
    if isinstance(item, str):
        return item, {}
    if isinstance(item, dict):
        if "choices" in item:
            choice = (item.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            return str(message.get("content") or ""), dict(item.get("usage") or {})
        return json.dumps(item, ensure_ascii=False), {}
    return str(item), {}


def load_deepseek_response(name: str) -> dict[str, Any]:
    path = FIXTURE_DIR / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def load_content(name: str) -> str:
    payload = load_deepseek_response(name)
    return payload["choices"][0]["message"]["content"]


def configured_storyboard_response(
    aspect_ratio: AspectRatio = "16:9", target_duration_sec: int = DEFAULT_DURATION_SEC
) -> dict[str, Any]:
    """Synthetic offline response derived from fixtures; never calls a model."""
    response = load_deepseek_response("storyboard_ok")
    payload = json.loads(response["choices"][0]["message"]["content"])
    originals = payload["shots"]
    minimum, maximum = shot_count_range(target_duration_sec)
    count = min(maximum, max(minimum, target_duration_sec // 5))
    planned = []
    for index in range(count):
        shot = dict(originals[index % len(originals)])
        shot["shot_no"] = index + 1
        shot["visual_prompt"] = (
            shot["visual_prompt"].rsplit("，", 1)[0] + "，" + COMPOSITION[aspect_ratio]
        )
        planned.append(shot)
    response["choices"][0]["message"]["content"] = json.dumps(
        {"shots": planned}, ensure_ascii=False
    )
    return response


class FixtureProvider(LLMProvider):
    """Replay a queue of canned replies in order."""

    name = "fixture"

    def __init__(
        self,
        responses: Iterable[Any],
        *,
        model: str | None = None,
        call_logger=None,
        usd_cny_rate: float = 7.2,
    ) -> None:
        super().__init__(call_logger=call_logger)
        self.responses = list(responses)
        if not self.responses:
            raise ValueError("FixtureProvider 至少需要一条响应")
        self.model = normalize_model(model or DEFAULT_MODEL)
        self.timeout = 5.0
        self.usd_cny_rate = usd_cny_rate
        self.calls: list[list[dict[str, str]]] = []
        self._index = 0

    def _next(self) -> Any:
        item = self.responses[min(self._index, len(self.responses) - 1)]
        self._index += 1
        return item

    def _complete(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
        purpose: str,
        timeout: float,
    ) -> CompletionRaw:
        del temperature, max_tokens, purpose, timeout
        self.calls.append(messages)
        started = time.perf_counter()
        text, usage = _content_and_usage(self._next())
        if not text.strip():
            raise LLMResponseError("DeepSeek 返回空内容（fixture）")
        body = {"messages": messages, "model": self.model}
        return CompletionRaw(
            text=text,
            usage=usage,
            http_status=200,
            latency_ms=int((time.perf_counter() - started) * 1000),
            request_payload=body,
            response_payload=None,
        )

    @staticmethod
    def _split_tokens(payload: dict[str, Any]) -> tuple[int, int, int, int]:
        prompt = int(payload.get("prompt_tokens", 0) or 0)
        completion = int(payload.get("completion_tokens", 0) or 0)
        hit = payload.get("prompt_cache_hit_tokens")
        if hit is None:
            hit = (payload.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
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


__all__ = ["FixtureProvider", "load_deepseek_response", "load_content", "LLMError"]
