"""Provider-neutral LLM interface.

One interface, several adapters (``deepseek`` for the real API, ``fixture`` for
tests and offline dry runs).  ``chat_json`` owns the whole hardening loop:
ask, log the call, parse JSON, validate against a pydantic schema, and retry at
most ``max_retries`` extra times while feeding the failure reason back into the
next prompt.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ValidationError

from app.models.script import UsageModel
from app.providers.llm.pricing import normalize_model, to_usd

DEFAULT_USD_CNY_RATE = 7.2


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class LLMError(Exception):
    """Base class for every provider failure."""


class LLMTransportError(LLMError):
    """Network / HTTP level failure.  ``retryable`` decides whether we try again."""

    retryable = True

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


class LLMResponseError(LLMError):
    """The API answered, but the payload is unusable (empty / not JSON)."""

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


class LLMValidationError(LLMError):
    """JSON was valid but did not satisfy the pydantic schema or business rules."""

    def __init__(self, message: str, *, errors: Iterable[Any] | None = None) -> None:
        super().__init__(message)
        self.errors = list(errors or ())


class LLMExhaustedError(LLMError):
    """Every attempt failed; surfaced to the caller as HTTP 502."""

    def __init__(self, message: str, *, attempts: int, last_error: Exception | None = None) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.last_error = last_error


# --------------------------------------------------------------------------- #
# Usage bookkeeping
# --------------------------------------------------------------------------- #


@dataclass
class Usage:
    """Accumulated token / cost counters for one ``chat_json`` call."""

    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    reasoning_tokens: int = 0
    cost_cny: Decimal = field(default_factory=lambda: Decimal("0"))
    cost_usd: Decimal = field(default_factory=lambda: Decimal("0"))
    peak: bool = False
    calls: int = 0

    def add(
        self,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int = 0,
        reasoning_tokens: int = 0,
        cost_cny: Decimal | float = 0,
        peak: bool = False,
        model: str | None = None,
    ) -> None:
        self.prompt_tokens += int(prompt_tokens)
        self.completion_tokens += int(completion_tokens)
        self.total_tokens = self.prompt_tokens + self.completion_tokens
        self.cache_hit_tokens += int(cache_hit_tokens)
        self.cache_miss_tokens += int(cache_miss_tokens)
        self.reasoning_tokens += int(reasoning_tokens)
        self.cost_cny += Decimal(str(cost_cny))
        self.cost_usd = to_usd(self.cost_cny)
        self.peak = self.peak or bool(peak)
        self.calls += 1
        if model:
            self.model = model

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cache_hit_tokens": self.cache_hit_tokens,
            "cache_miss_tokens": self.cache_miss_tokens,
            "cost_cny": float(self.cost_cny),
            "cost_usd": float(self.cost_usd),
            "calls": self.calls,
        }

    def as_model(self) -> UsageModel:
        return UsageModel(**self.as_dict())


@dataclass
class CompletionRaw:
    """One raw round-trip with the provider."""

    text: str
    usage: dict[str, Any]
    http_status: int
    latency_ms: int
    request_payload: dict[str, Any]
    response_payload: dict[str, Any] | None = None


@dataclass
class ChatJSONResult:
    data: BaseModel
    usage: Usage
    raw: CompletionRaw
    attempts: int
    model: str
    call_ids: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_json(raw: str) -> Any:
    """Pull a JSON value out of a model reply (bare, fenced, or chatty)."""
    if raw is None:
        raise LLMResponseError("模型返回为空")
    text = raw.strip()
    if not text:
        raise LLMResponseError("模型返回为空字符串")

    fenced = _FENCE.search(text)
    if fenced:
        text = fenced.group(1).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass

    raise LLMResponseError(f"模型输出不是合法 JSON：{text[:120]!r}")


def summarize_validation_error(exc: Exception) -> str:
    """Render a pydantic / business-rule error as a short retry hint."""
    if isinstance(exc, ValidationError):
        parts = []
        for error in exc.errors()[:6]:
            location = ".".join(str(item) for item in error.get("loc", ())) or "<root>"
            parts.append(f"{location}: {error.get('msg', '')}")
        return "；".join(parts)
    return str(exc)


def prompt_sha(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:32]


# --------------------------------------------------------------------------- #
# Provider contract
# --------------------------------------------------------------------------- #

RETRY_HEADER = "## 上一次输出不合法"


class LLMProvider(ABC):
    """Every adapter returns a validated pydantic object plus its usage."""

    name = "llm"
    model = "unknown"
    usd_cny_rate = DEFAULT_USD_CNY_RATE

    def __init__(self, *, call_logger: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.call_logger = call_logger

    # -- adapter hooks ---------------------------------------------------- #

    @abstractmethod
    def _complete(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
        purpose: str,
        timeout: float,
    ) -> CompletionRaw:
        """Perform exactly one round-trip; raise LLMError subclasses on failure."""

    # -- template method --------------------------------------------------- #

    def chat_json(
        self,
        prompt: str,
        schema: type[BaseModel],
        *,
        system: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        max_retries: int = 2,
        purpose: str = "llm",
        meta: dict[str, Any] | None = None,
        validator: Callable[[BaseModel], None] | None = None,
    ) -> ChatJSONResult:
        attempts_allowed = max(1, int(max_retries) + 1)
        current_prompt = prompt
        usage = Usage(model=self.model)
        call_ids: list[str] = []
        last_error: Exception | None = None

        for attempt in range(1, attempts_allowed + 1):
            messages = self._build_messages(system, current_prompt)
            started = time.perf_counter()
            try:
                raw = self._complete(
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    purpose=purpose,
                    timeout=getattr(self, "timeout", 180.0),
                )
            except LLMError as exc:
                latency = int((time.perf_counter() - started) * 1000)
                last_error = exc
                self._record(
                    meta=meta,
                    purpose=purpose,
                    attempt=attempt,
                    ok=False,
                    error=str(exc),
                    prompt=current_prompt,
                    latency_ms=latency,
                    http_status=getattr(exc, "http_status", None),
                )
                if not getattr(exc, "retryable", True):
                    raise LLMExhaustedError(
                        f"调用被拒绝且不可重试（purpose={purpose}）：{exc}",
                        attempts=attempt,
                        last_error=exc,
                    ) from exc
                if attempt < attempts_allowed:
                    self._backoff(attempt)
                continue

            self._absorb_usage(usage, raw, purpose=purpose, meta=meta, attempt=attempt)
            try:
                parsed = extract_json(raw.text)
                data = schema.model_validate(parsed)
                if validator is not None:
                    validator(data)
            except (LLMError, ValidationError, ValueError, TypeError) as exc:
                reason = summarize_validation_error(exc)
                last_error = exc
                self._record(
                    meta=meta,
                    purpose=purpose,
                    attempt=attempt,
                    ok=False,
                    error=f"校验失败：{reason}",
                    prompt=current_prompt,
                    latency_ms=raw.latency_ms,
                    http_status=raw.http_status,
                    usage=raw.usage,
                )
                if attempt < attempts_allowed:
                    current_prompt = self._retry_prompt(prompt, reason)
                    self._backoff(attempt)
                continue

            self._record(
                meta=meta,
                purpose=purpose,
                attempt=attempt,
                ok=True,
                error=None,
                prompt=current_prompt,
                latency_ms=raw.latency_ms,
                http_status=raw.http_status,
                usage=raw.usage,
            )
            return ChatJSONResult(
                data=data,
                usage=usage,
                raw=raw,
                attempts=attempt,
                model=self.model,
                call_ids=call_ids,
            )

        raise LLMExhaustedError(
            f"LLM 连续 {attempts_allowed} 次未给出合法结果（purpose={purpose}）：{last_error}",
            attempts=attempts_allowed,
            last_error=last_error,
        )

    # -- internals --------------------------------------------------------- #

    @staticmethod
    def _build_messages(system: str | None, prompt: str) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return messages

    @staticmethod
    def _retry_prompt(prompt: str, reason: str) -> str:
        head = prompt.split(RETRY_HEADER, 1)[0].rstrip()
        return (
            f"{head}\n\n{RETRY_HEADER}\n"
            f"上一次的返回无法通过校验，原因：{reason}\n"
            "请严格按 JSON 结构与字段要求重新输出，只输出 JSON，不要任何解释。"
        )

    @staticmethod
    def _backoff(attempt: int) -> None:
        time.sleep(min(0.4 * (2 ** (attempt - 1)), 3.0))

    def _absorb_usage(
        self,
        usage: Usage,
        raw: CompletionRaw,
        *,
        purpose: str,
        meta: dict[str, Any] | None,
        attempt: int,
    ) -> None:
        payload = raw.usage or {}
        self._enrich_usage(usage, payload)

    def _enrich_usage(self, usage: Usage, payload: dict[str, Any]) -> None:
        """Adapters override this to add their token/cost accounting."""
        del usage, payload

    def _record(
        self,
        *,
        meta: dict[str, Any] | None,
        purpose: str,
        attempt: int,
        ok: bool,
        error: str | None,
        prompt: str,
        latency_ms: int,
        http_status: int | None = None,
        usage: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        del http_status, latency_ms
        if self.call_logger is None:
            return None
        payload = usage or {}
        record = {
            "provider": self.name,
            "model": self.model,
            "purpose": purpose,
            "prompt_tokens": int(payload.get("prompt_tokens", 0) or 0),
            "completion_tokens": int(payload.get("completion_tokens", 0) or 0),
            "cost_estimate": float(to_usd(self._cost_cny(payload), self.usd_cny_rate)),
            "attempt": attempt,
            "ok": bool(ok),
            "error": error,
            "prompt_sha": prompt_sha(prompt),
            "episode_id": self._as_uuid((meta or {}).get("episode_id")),
        }
        try:
            self.call_logger(record)
        except Exception:  # pragma: no cover - logging must never break a call
            pass
        return record

    @staticmethod
    def _as_uuid(value: Any) -> UUID | None:
        if value is None or value == "":
            return None
        return value if isinstance(value, UUID) else UUID(str(value))

    def _cost_cny(self, payload: dict[str, Any]) -> Decimal:
        del payload
        return Decimal("0")


def resolve_model(model: str | None) -> str:
    return normalize_model(model)
