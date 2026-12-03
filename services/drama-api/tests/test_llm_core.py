"""Provider-agnostic behaviour: JSON extraction, retries, usage accounting."""

import pytest

from app.models.script import OutlineOut
from app.providers.llm.base import (
    LLMExhaustedError,
    LLMProvider,
    LLMResponseError,
    LLMTransportError,
    extract_json,
)
from app.providers.llm.fixture import FixtureProvider
from app.rules import BusinessRuleError, validate_outline
from tests.conftest import load_fixture


def _outline_provider(*items: object) -> FixtureProvider:
    provider = FixtureProvider(list(items))
    provider._backoff = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    return provider


class _BoomProvider(LLMProvider):
    name = "boom"
    model = "boom-1"

    def __init__(self, error: Exception, **kwargs):
        super().__init__(**kwargs)
        self.error = error
        self.calls = 0

    def _complete(self, messages, *, temperature, max_tokens, purpose, timeout):
        self.calls += 1
        raise self.error


def test_extract_json_accepts_plain_payload():
    assert extract_json('{"a": 1, "b": [2]}') == {"a": 1, "b": [2]}


def test_extract_json_strips_markdown_fence():
    raw = '```json\n{"drama_title": "重生", "episodes": []}\n```'
    assert extract_json(raw)["drama_title"] == "重生"


def test_extract_json_ignores_surrounding_prose():
    raw = '好的，下面是结果：\n{"a": {"b": 2}}\n希望有帮助。'
    assert extract_json(raw) == {"a": {"b": 2}}


def test_extract_json_rejects_truncated_payload():
    with pytest.raises(LLMResponseError, match="合法 JSON"):
        extract_json('{"drama_title": "重生", "characters": [')


def test_extract_json_rejects_empty_payload():
    with pytest.raises(LLMResponseError):
        extract_json("   ")


def test_chat_json_returns_validated_object_and_usage():
    provider = _outline_provider(load_fixture("outline_ok"))

    result = provider.chat_json("生成大纲", OutlineOut)

    assert result.attempts == 1
    assert result.data.drama_title == "重生后我踹了渣男"
    assert len(result.data.characters) == 4
    assert result.usage.prompt_tokens == 2400
    assert result.usage.completion_tokens == 1200
    assert result.usage.calls == 1
    assert result.usage.cost_cny > 0
    assert result.usage.cost_usd > 0


def test_chat_json_retries_after_invalid_json():
    provider = _outline_provider("这不是 JSON", load_fixture("outline_ok"))

    result = provider.chat_json("生成大纲", OutlineOut)

    assert result.attempts == 2
    assert len(provider.calls) == 2
    assert "上一次输出不合法" in provider.calls[1][-1]["content"]


def test_chat_json_raises_after_exhausting_retries():
    provider = _outline_provider("nope", "still nope", "nope again")

    with pytest.raises(LLMExhaustedError) as excinfo:
        provider.chat_json("生成大纲", OutlineOut, purpose="outline")

    assert excinfo.value.attempts == 3
    assert "outline" in str(excinfo.value)
    assert len(provider.calls) == 3


def test_chat_json_honours_zero_retries():
    provider = _outline_provider("nope", load_fixture("outline_ok"))

    with pytest.raises(LLMExhaustedError):
        provider.chat_json("生成大纲", OutlineOut, max_retries=0)

    assert len(provider.calls) == 1


def test_business_validator_failure_triggers_retry():
    provider = _outline_provider(load_fixture("outline_bad_numbering"), load_fixture("outline_ok"))

    result = provider.chat_json(
        "生成大纲", OutlineOut, validator=lambda out: validate_outline(out, 3)
    )

    assert result.attempts == 2
    assert "连续编号" in provider.calls[1][-1]["content"]


def test_retryable_transport_error_is_retried():
    error = LLMTransportError("DeepSeek 返回 503", http_status=503)
    provider = _BoomProvider(error)

    with pytest.raises(LLMExhaustedError):
        provider.chat_json("生成大纲", OutlineOut, max_retries=1)

    assert provider.calls == 2


def test_non_retryable_transport_error_fails_fast():
    error = LLMTransportError("DeepSeek 返回 401", http_status=401)
    error.retryable = False
    provider = _BoomProvider(error)

    with pytest.raises(LLMExhaustedError) as excinfo:
        provider.chat_json("生成大纲", OutlineOut)

    assert excinfo.value.attempts == 1
    assert provider.calls == 1


def test_call_logger_receives_one_record_per_attempt():
    records: list[dict] = []
    provider = FixtureProvider(["bad json", load_fixture("outline_ok")], call_logger=records.append)
    provider._backoff = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    provider.chat_json(
        "生成大纲",
        OutlineOut,
        purpose="outline",
        meta={"project_id": "11111111-1111-1111-1111-111111111111"},
    )

    assert len(records) == 2
    first, second = records
    assert first["ok"] is False and second["ok"] is True
    assert first["attempt"] == 1 and second["attempt"] == 2
    assert second["prompt_tokens"] == 2400
    assert second["completion_tokens"] == 1200
    assert second["cost_estimate"] > 0
    assert second["purpose"] == "outline"
    assert second["episode_id"] is None
    for key in (
        "provider",
        "model",
        "prompt_sha",
        "attempt",
        "ok",
        "prompt_tokens",
        "completion_tokens",
        "cost_estimate",
    ):
        assert key in second


def test_validator_error_message_is_reported():
    def reject(_outline):
        raise BusinessRuleError("集数必须是 3 集")

    provider = _outline_provider(load_fixture("outline_ok"))

    with pytest.raises(LLMExhaustedError) as excinfo:
        provider.chat_json("生成大纲", OutlineOut, validator=reject)

    assert "集数必须是 3 集" in str(excinfo.value)
