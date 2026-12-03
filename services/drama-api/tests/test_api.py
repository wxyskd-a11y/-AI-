"""HTTP layer: the full M1 chain through the FastAPI app."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.models.tables import llm_calls
from app.providers.llm.fixture import FixtureProvider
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
