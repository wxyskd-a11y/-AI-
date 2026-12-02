from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client(configured_env, monkeypatch):
    initialize = Mock()
    monkeypatch.setattr("app.main.initialize_database", initialize)
    monkeypatch.setattr("app.routers.health.check_database", lambda settings: True)
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        initialize.assert_called_once()
        yield client


def test_health_checks_database(client, monkeypatch):
    check = Mock(return_value=True)
    monkeypatch.setattr("app.routers.health.check_database", check)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}
    check.assert_called_once()


@pytest.mark.parametrize("raises", [False, True])
def test_health_database_unavailable(client, monkeypatch, raises):
    check = Mock(
        side_effect=RuntimeError("private-password") if raises else None, return_value=False
    )
    monkeypatch.setattr("app.routers.health.check_database", check)
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"error": {"code": "HTTP_503", "message": "Database unavailable."}}
    assert "private-password" not in response.text


def test_not_found_has_unified_error(client):
    response = client.get("/missing")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "HTTP_404"


def test_method_not_allowed_has_unified_error(client):
    response = client.post("/health")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "HTTP_405"


def test_request_validation_uses_unified_error(client):
    @client.app.get("/_test/validation")
    def validation_route(value: int):
        return {"value": value}

    response = client.get("/_test/validation", params={"value": "private-value"})
    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "VALIDATION_ERROR", "message": "Request validation failed."}
    }
    assert "private-value" not in response.text


def test_unexpected_errors_are_sanitized(client):
    @client.app.get("/_test/error")
    def error_route():
        raise RuntimeError("private-password")

    response = client.get("/_test/error")
    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "INTERNAL_ERROR", "message": "Internal server error."}
    }
    assert "private-password" not in response.text
