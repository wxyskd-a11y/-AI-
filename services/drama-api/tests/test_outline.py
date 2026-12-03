"""POST /script/outline: persistence, retry and failure handling."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.tables import characters, episodes, projects
from app.providers.llm.base import LLMExhaustedError
from app.services import script_service
from app.services.script_service import NotFound
from tests.helpers import call_rows, outline_request


def _rows(engine, table):
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(select(table)).mappings().all()]


def test_outline_is_persisted(engine, provider_factory):
    provider = provider_factory("outline_ok")

    outcome = script_service.create_outline(engine, provider, outline_request())

    project = _rows(engine, projects)[0]
    assert project["title"] == "重生后我踹了渣男"
    assert project["status"] == "outlined"
    assert project["episode_count"] == 3
    assert project["premise"].startswith("被未婚夫与闺蜜联手害死")
    assert project["logline"]

    cast = _rows(engine, characters)
    assert len(cast) == 4
    assert {row["name"] for row in cast} == {"林晚", "周砚", "苏晴", "沈墨"}
    assert all(row["appearance_prompt"] for row in cast)
    assert all(row["personality"] for row in cast)

    planned = _rows(engine, episodes)
    assert [row["episode_no"] for row in planned] == [1, 2, 3]
    assert all(row["end_hook"] for row in planned)
    assert all(row["script_json"] is None for row in planned)

    assert outcome.project_id == project["id"]
    assert set(outcome.episode_ids) == {1, 2, 3}
    assert outcome.attempts == 1
    assert outcome.usage.calls == 1


def test_outline_records_llm_call(engine, provider_factory):
    provider = provider_factory("outline_ok")

    outcome = script_service.create_outline(engine, provider, outline_request())

    rows = call_rows(engine, purpose="outline")
    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "fixture"
    assert row["model"] == "deepseek-flash"
    assert row["ok"] is True
    assert row["attempt"] == 1
    assert row["prompt_tokens"] == 2400
    assert row["completion_tokens"] == 1200
    assert row["cost_estimate"] > 0
    assert row["prompt_sha"]
    assert row["created_at"]
    assert outcome.project_id


def test_requested_title_mismatch_adds_warning(engine, provider_factory):
    provider = provider_factory("outline_ok")

    outcome = script_service.create_outline(engine, provider, outline_request(title="我的私人短剧"))

    assert outcome.warnings
    assert "剧名" in outcome.warnings[0]
    assert _rows(engine, projects)[0]["title"] == "重生后我踹了渣男"


def test_invalid_schema_is_retried(engine, provider_factory):
    provider = provider_factory("outline_bad_schema", "outline_ok")

    outcome = script_service.create_outline(engine, provider, outline_request())

    assert outcome.attempts == 2
    rows = call_rows(engine, purpose="outline")
    assert [row["ok"] for row in rows] == [False, True]
    assert "上一次输出不合法" in provider.calls[1][1]["content"]


def test_wrong_episode_count_is_retried(engine, provider_factory):
    provider = provider_factory("outline_bad_numbering", "outline_ok")

    outcome = script_service.create_outline(engine, provider, outline_request())

    assert outcome.attempts == 2
    assert "连续编号" in provider.calls[1][1]["content"]


def test_exhausted_retries_mark_project_failed(engine, provider_factory):
    provider = provider_factory("outline_bad_schema", "outline_bad_numbering", "outline_bad_schema")

    with pytest.raises(LLMExhaustedError):
        script_service.create_outline(engine, provider, outline_request())

    project = _rows(engine, projects)[0]
    assert project["status"] == "outline_failed"
    assert _rows(engine, characters) == []
    assert _rows(engine, episodes) == []
    assert len(call_rows(engine, purpose="outline")) == 3


def test_missing_episode_raises_not_found(engine):
    with pytest.raises(NotFound):
        script_service.generate_episode_script(engine, provider=None, episode_id=uuid4())


def test_unknown_project_returns_none(engine):
    assert script_service.get_project(engine, uuid4()) is None
