import pytest
from fastapi.testclient import TestClient

from app.config import ConfigurationError, load_settings
from app.main import create_app


@pytest.mark.parametrize(
    "key",
    [
        "DB_HOST",
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "MINIO_ENDPOINT",
        "MINIO_ROOT_USER",
        "MINIO_ROOT_PASSWORD",
        "MINIO_BUCKET",
    ],
)
@pytest.mark.parametrize("value", [None, ""])
def test_missing_required_config_fails_startup(configured_env, monkeypatch, key, value):
    if value is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, value)
    with pytest.raises(ConfigurationError, match=key), TestClient(create_app()):
        pass


def test_optional_provider_keys_can_be_empty(configured_env, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    settings = load_settings()
    assert settings.deepseek_api_key is None
    assert settings.gemini_api_key is None


def test_invalid_config_does_not_expose_secrets(configured_env, monkeypatch):
    monkeypatch.setenv("DB_PORT", "sensitive-invalid-value")
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert "DB_PORT" in str(error.value)
    assert "sensitive-invalid-value" not in str(error.value)
    assert "test-placeholder" not in str(error.value)


def test_database_initialization_failure_stops_startup(configured_env, monkeypatch):
    def fail(settings):
        raise RuntimeError("private-password")

    monkeypatch.setattr("app.main.initialize_database", fail)
    with pytest.raises(RuntimeError, match="Database initialization failed") as error:
        with TestClient(create_app()):
            pass
    assert "private-password" not in str(error.value)
