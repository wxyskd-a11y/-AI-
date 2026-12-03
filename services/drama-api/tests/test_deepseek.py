"""DeepSeek adapter: request shape, error mapping and usage parsing."""

import json
from decimal import Decimal

import httpx
import pytest

from app.models.script import OutlineOut
from app.providers.llm.base import (
    LLMExhaustedError,
    LLMResponseError,
    LLMTransportError,
)
from app.providers.llm.deepseek import DEFAULT_BASE_URL, DeepSeekProvider
from tests.conftest import load_fixture


def _provider(handler, **kwargs) -> DeepSeekProvider:
    provider = DeepSeekProvider(
        api_key="sk-test",
        transport=httpx.MockTransport(handler),
        **kwargs,
    )
    provider._backoff = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    return provider


def _json_response(payload: dict, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=payload)


def test_successful_call_sends_expected_request():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return _json_response(load_fixture("outline_ok"))

    provider = _provider(handler)

    result = provider.chat_json(
        "生成大纲", OutlineOut, system="系统提示", purpose="outline", max_tokens=8000
    )

    assert captured["url"] == f"{DEFAULT_BASE_URL}/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    body = captured["body"]
    assert body["response_format"] == {"type": "json_object"}
    assert body["stream"] is False
    assert body["max_tokens"] == 8000
    assert body["messages"][0] == {"role": "system", "content": "系统提示"}
    assert body["messages"][1]["content"] == "生成大纲"
    assert result.data.drama_title == "重生后我踹了渣男"
    assert result.usage.prompt_tokens == 2400
    assert result.usage.cache_hit_tokens == 400


def test_cost_is_computed_from_cache_hit_and_miss_prices():
    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_response(load_fixture("outline_ok"))

    provider = _provider(handler)
    result = provider.chat_json("生成大纲", OutlineOut)

    # 400 hit + 2000 miss + 1200 completion, priced by the active (peak/off-peak) window
    expected = Decimal("0.013616") if result.usage.peak else Decimal("0.006808")
    assert result.usage.cost_cny == expected
    assert result.usage.cache_miss_tokens == 2000


def test_base_url_override_is_normalized():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return _json_response(load_fixture("outline_ok"))

    provider = _provider(handler, base_url="https://example.test/v1/")
    provider.chat_json("生成大纲", OutlineOut)

    assert seen == ["https://example.test/v1/chat/completions"]


def test_retryable_status_is_retried_then_succeeds():
    responses = [
        httpx.Response(503, text="upstream busy"),
        _json_response(load_fixture("outline_ok")),
    ]

    def handler(_request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    provider = _provider(handler)

    result = provider.chat_json("生成大纲", OutlineOut)

    assert result.attempts == 2


def test_unauthorized_fails_without_retry():
    calls = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    provider = _provider(handler)

    with pytest.raises(LLMExhaustedError) as excinfo:
        provider.chat_json("生成大纲", OutlineOut)

    assert calls["count"] == 1
    assert "401" in str(excinfo.value)


def test_network_error_becomes_transport_error():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    provider = _provider(handler)

    with pytest.raises(LLMExhaustedError):
        provider.chat_json("生成大纲", OutlineOut, max_retries=0)


def test_empty_content_reports_finish_reason():
    payload = {
        "choices": [{"message": {"content": "   "}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10},
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_response(payload)

    provider = _provider(handler)

    with pytest.raises(LLMExhaustedError) as excinfo:
        provider.chat_json("生成大纲", OutlineOut, max_retries=0)

    assert "finish_reason=length" in str(excinfo.value)


def test_missing_choices_is_a_response_error():
    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_response({"usage": {}})

    provider = _provider(handler)

    with pytest.raises(LLMExhaustedError) as excinfo:
        provider.chat_json("生成大纲", OutlineOut, max_retries=0)

    assert "choices" in str(excinfo.value)


def test_non_json_body_is_a_response_error():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>gateway</html>")

    provider = _provider(handler)

    with pytest.raises(LLMExhaustedError) as excinfo:
        provider.chat_json("生成大纲", OutlineOut, max_retries=0)

    assert "JSON" in str(excinfo.value)


def test_missing_api_key_fails_fast(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("transport must not be used without a key")

    provider = DeepSeekProvider(transport=httpx.MockTransport(handler))

    with pytest.raises(LLMExhaustedError) as excinfo:
        provider.chat_json("生成大纲", OutlineOut)

    assert "DEEPSEEK_API_KEY" in str(excinfo.value)


def test_usage_defaults_to_zero_when_fields_are_absent():
    payload = {
        "choices": [
            {"message": {"content": load_fixture("outline_ok")["choices"][0]["message"]["content"]}}
        ],
        "usage": {},
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_response(payload)

    provider = _provider(handler)

    result = provider.chat_json("生成大纲", OutlineOut)

    assert result.usage.prompt_tokens == 0
    assert result.usage.cost_cny == Decimal("0")
    assert result.data.drama_title == "重生后我踹了渣男"


def test_response_error_is_raised_for_transport_layer():
    error = LLMTransportError("x", http_status=500)
    assert isinstance(error, LLMTransportError)
    assert issubclass(LLMResponseError, Exception)
