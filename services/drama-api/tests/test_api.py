"""HTTP layer: the full M1 chain through the FastAPI app."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.database import make_call_logger
from app.models.tables import llm_calls
from app.project_config import COMPOSITION
from app.providers.llm.fixture import FixtureProvider, configured_storyboard_response
from tests.conftest import load_fixture


@pytest.fixture
def client(engine, configured_env, monkeypatch):
    provider = FixtureProvider(
        [
            load_fixture("outline_ok"),
            load_fixture("episode_ok"),
            load_fixture("storyboard_ok"),
        ]
    )
    provider._backoff = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    def factory(**kwargs):
        provider.call_logger = kwargs.get("call_logger")
        return provider

    monkeypatch.setattr(main_module, "initialize_database", lambda settings: None)
    monkeypatch.setattr(main_module, "create_engine_for", lambda settings: engine)
    monkeypatch.setattr(main_module, "DeepSeekProvider", factory)
    monkeypatch.setattr("app.routers.health.check_database", lambda settings: True)

    with TestClient(main_module.create_app()) as test_client:
        yield test_client


def test_health_endpoint(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_full_chain_through_http(client, engine):
    outline = client.post(
        "/script/outline",
        json={
            "genre": "重生逆袭",
            "premise": "被未婚夫与闺蜜联手害死的林晚重生回订婚宴当晚，她决定先一步掀了桌子。",
            "episode_count": 3,
            "target_duration_sec": 72,
        },
    )
    assert outline.status_code == 200, outline.text
    body = outline.json()
    assert body["drama_title"] == "重生后我踹了渣男"
    assert len(body["characters"]) == 4
    assert len(body["episodes"]) == 3
    assert body["usage"]["calls"] == 1

    project_id = body["project_id"]
    episode_id = body["episodes"][0]["episode_id"]

    script = client.post("/script/episode", json={"episode_id": episode_id})
    assert script.status_code == 200, script.text
    assert len(script.json()["scenes"]) == 4

    storyboard = client.post("/storyboard/split", json={"episode_id": episode_id})
    assert storyboard.status_code == 200, storyboard.text
    shots_body = storyboard.json()
    assert len(shots_body["shots"]) == 15
    assert shots_body["stats"]["high_ratio"] <= 0.2
    assert shots_body["stats"]["shot_count"] == 15

    project = client.get(f"/projects/{project_id}")
    assert project.status_code == 200
    detail = project.json()
    assert detail["project"]["status"] == "storyboarded"
    assert len(detail["characters"]) == 4
    assert [episode["episode_no"] for episode in detail["episodes"]] == [1, 2, 3]
    assert detail["episodes"][0]["has_script"] is True

    shots = client.get(f"/episodes/{episode_id}/shots")
    assert shots.status_code == 200
    assert shots.json()["shot_count"] == 15
    assert all("dialogue" in shot for shot in shots.json()["shots"])

    with engine.connect() as connection:
        assert len(connection.execute(llm_calls.select()).fetchall()) == 3


def test_invalid_request_is_rejected_by_pydantic(client):
    response = client.post(
        "/script/outline",
        json={"genre": "重生逆袭", "premise": "太短", "episode_count": 0},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_unknown_episode_returns_not_found(client):
    response = client.post("/script/episode", json={"episode_id": str(uuid4())})

    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "NOT_FOUND"
    assert body["error"]["message"].startswith("剧集不存在")


def test_split_before_script_returns_invalid_request(client):
    outline = client.post(
        "/script/outline",
        json={
            "genre": "重生逆袭",
            "premise": "被未婚夫与闺蜜联手害死的林晚重生回订婚宴当晚，她决定先一步掀了桌子。",
            "episode_count": 3,
            "target_duration_sec": 72,
        },
    ).json()

    response = client.post(
        "/storyboard/split", json={"episode_id": outline["episodes"][0]["episode_id"]}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


def test_llm_exhaustion_returns_502(engine, configured_env, monkeypatch):
    provider = FixtureProvider(
        [load_fixture("storyboard_invalid_json")] * 3,
    )
    provider._backoff = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    def factory(**kwargs):
        provider.call_logger = kwargs.get("call_logger")
        return provider

    monkeypatch.setattr(main_module, "initialize_database", lambda settings: None)
    monkeypatch.setattr(main_module, "create_engine_for", lambda settings: engine)
    monkeypatch.setattr(main_module, "DeepSeekProvider", factory)
    monkeypatch.setattr("app.routers.health.check_database", lambda settings: True)

    with TestClient(main_module.create_app()) as client:
        response = client.post(
            "/script/outline",
            json={
                "genre": "重生逆袭",
                "premise": "被未婚夫与闺蜜联手害死的林晚重生回订婚宴当晚，她决定先一步掀了桌子。",
                "episode_count": 3,
                "target_duration_sec": 72,
            },
        )

    assert response.status_code == 502
    body = response.json()
    assert body["error"]["code"] == "LLM_EXHAUSTED"
    assert "3" in body["error"]["message"]


def test_unknown_project_returns_not_found(client):
    response = client.get(f"/projects/{uuid4()}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize(
    "options, ratio, duration, mode, bounds, count",
    [
        ({}, "16:9", 180, "original", "30～45", 36),
        (
            {"aspect_ratio": "9:16", "target_duration_sec": 120, "content_mode": "fan"},
            "9:16",
            120,
            "fan",
            "20～30",
            24,
        ),
        ({"target_duration_sec": 360}, "16:9", 360, "original", "60～90", 72),
    ],
)
def test_project_settings_flow_through_all_text_endpoints(
    client, engine, options, ratio, duration, mode, bounds, count
):
    provider = FixtureProvider(
        [
            load_fixture("outline_ok"),
            load_fixture("episode_ok"),
            configured_storyboard_response(ratio, duration),
        ],
        call_logger=make_call_logger(engine),
    )
    client.app.state.provider = provider
    response = client.post(
        "/script/outline",
        json={
            "genre": "测试",
            "premise": "画幅和时长配置贯通测试",
            "episode_count": 3,
            **options,
        },
    )
    assert response.status_code == 200, response.text
    outline = response.json()
    episode_id = outline["episodes"][0]["episode_id"]
    assert client.post("/script/episode", json={"episode_id": episode_id}).status_code == 200
    result = client.post("/storyboard/split", json={"episode_id": episode_id})
    assert result.status_code == 200, result.text
    assert len(result.json()["shots"]) == count
    assert result.json()["stats"]["high_ratio"] <= 0.2
    detail = client.get(f"/projects/{outline['project_id']}").json()["project"]
    assert (detail["aspect_ratio"], detail["target_duration_sec"], detail["content_mode"]) == (
        ratio,
        duration,
        mode,
    )
    for messages in provider.calls:
        prompt = messages[1]["content"]
        assert COMPOSITION[ratio] in prompt
        assert bounds in prompt
        assert f"{duration} 秒" in prompt
        assert COMPOSITION["9:16" if ratio == "16:9" else "16:9"] not in prompt
    assert len(provider.calls) == 3


@pytest.mark.parametrize(
    "options",
    [
        {"aspect_ratio": "1:1"},
        {"aspect_ratio": None},
        {"content_mode": "other"},
        {"target_duration_sec": 0},
        {"target_duration_sec": -1},
        {"target_duration_sec": 1.5},
        {"target_duration_sec": "180"},
        {"target_duration_sec": None},
    ],
)
def test_invalid_project_settings_return_422(client, options):
    result = client.post(
        "/script/outline",
        json={
            "genre": "测试",
            "premise": "配置校验测试",
            "episode_count": 3,
            **options,
        },
    )
    assert result.status_code == 422
    assert result.json()["error"]["code"] == "VALIDATION_ERROR"
