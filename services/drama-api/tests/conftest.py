import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.database import make_call_logger
from app.models.tables import metadata
from app.providers.llm.fixture import FixtureProvider

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "deepseek"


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


@pytest.fixture
def engine():
    """Throwaway in-memory SQLite database mirroring the PostgreSQL tables."""
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _record):  # pragma: no cover - trivial
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def load_fixture(name: str) -> dict:
    """Load a recorded DeepSeek response envelope."""
    return json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def fixture_loader():
    return load_fixture


@pytest.fixture
def provider_factory(engine):
    """Build a FixtureProvider from fixture names, logging calls into the DB."""

    def build(*names: str, model: str = "deepseek-flash") -> FixtureProvider:
        provider = FixtureProvider(
            [load_fixture(name) for name in names],
            model=model,
            call_logger=make_call_logger(engine),
        )
        provider._backoff = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
        return provider

    return build
