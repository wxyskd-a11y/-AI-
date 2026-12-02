import pytest

from app.config import Settings


@pytest.fixture
def configured_env(monkeypatch):
    values = {
        "DB_HOST": "postgres",
        "POSTGRES_DB": "drama_test",
        "POSTGRES_USER": "test_user",
        "POSTGRES_PASSWORD": "test-placeholder",
        "MINIO_ENDPOINT": "http://minio:9000",
        "MINIO_ROOT_USER": "test-user",
        "MINIO_ROOT_PASSWORD": "test-placeholder",
        "MINIO_BUCKET": "test-assets",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    # Do not let the developer's optional configuration influence tests.
    for key in ("DB_PORT", "BUDGET_LIMIT_USD", "DEEPSEEK_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    return values
