"""Database bootstrap, session management and LLM call logging.

M0 kept this file intentionally tiny (raw psycopg connection + one schema file).
M1 adds:

* a SQLAlchemy engine used by the script/storyboard services,
* a versioned migration runner for ``db/migrations/*.sql``,
* :func:`make_call_logger`, the sink that writes one ``llm_calls`` row per
  provider round-trip.

``db/schema.sql`` remains the bootstrap definition; every later change is a
numbered file in ``db/migrations`` applied once and recorded in
``schema_migrations``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.models.tables import llm_calls, schema_migrations, utcnow

logger = logging.getLogger(__name__)


def _find_db_file(filename: str) -> Path:
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "db" / filename
        if candidate.exists():
            return candidate
    return Path("/app/db") / filename


SCHEMA_PATH = _find_db_file("schema.sql")
MIGRATIONS_DIR = SCHEMA_PATH.parent / "migrations"

ADVISORY_LOCK_KEY = 730001


def build_url(settings: Settings) -> URL:
    return URL.create(
        "postgresql+psycopg",
        host=settings.db_host,
        port=settings.db_port,
        database=settings.postgres_db,
        username=settings.postgres_user,
        password=settings.postgres_password.get_secret_value(),
    )


def create_engine_for(settings: Settings) -> Engine:
    """Engine for application queries (connection pool, pre-ping enabled)."""
    return create_engine(
        build_url(settings),
        connect_args={"connect_timeout": 5},
        pool_pre_ping=True,
        future=True,
    )


@contextmanager
def connect(settings: Settings) -> Iterator[Any]:
    """M0-compatible raw connection used by the health check."""
    engine = create_engine(
        build_url(settings),
        connect_args={"connect_timeout": 5},
        poolclass=NullPool,
        future=True,
    )
    proxy = engine.raw_connection()
    try:
        yield proxy.driver_connection
        proxy.commit()
    except Exception:
        proxy.rollback()
        raise
    finally:
        proxy.close()
        engine.dispose()


# --------------------------------------------------------------------------- #
# Schema + migrations
# --------------------------------------------------------------------------- #


def _apply_schema(connection: Any) -> None:
    connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": ADVISORY_LOCK_KEY})
    # SQL files contain PostgreSQL format('%I', ...) and may contain literal %.
    # With no parameters, bypass DBAPI binding instead of interpreting those as placeholders.
    connection.exec_driver_sql(
        SCHEMA_PATH.read_text(encoding="utf-8"), execution_options={"no_parameters": True}
    )


def _apply_migrations(connection: Any) -> None:
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version TEXT PRIMARY KEY, "
        "applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )
    applied = set(
        connection.exec_driver_sql("SELECT version FROM schema_migrations").scalars().all()
    )
    if not MIGRATIONS_DIR.exists():
        return
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if path.name in applied:
            continue
        connection.exec_driver_sql(
            path.read_text(encoding="utf-8"), execution_options={"no_parameters": True}
        )
        connection.execute(
            schema_migrations.insert().values(version=path.name, applied_at=utcnow())
        )
        logger.info("applied migration %s", path.name)


def initialize_database(settings: Settings) -> None:
    """Bootstrap the schema and run pending migrations inside one transaction."""
    engine = create_engine_for(settings)
    try:
        with engine.begin() as connection:
            _apply_schema(connection)
            _apply_migrations(connection)
    finally:
        engine.dispose()


def check_database(settings: Settings) -> bool:
    with connect(settings) as connection:
        return connection.execute("SELECT 1").fetchone() == (1,)


# --------------------------------------------------------------------------- #
# LLM call logging
# --------------------------------------------------------------------------- #


def make_call_logger(engine: Engine) -> Callable[[dict[str, Any]], None]:
    """Return a sink that persists one ``llm_calls`` row per provider attempt."""

    def log(record: dict[str, Any]) -> None:
        now = utcnow()
        payload = {
            "id": uuid4(),
            "provider": record.get("provider") or "unknown",
            "model": record.get("model") or "unknown",
            "purpose": record.get("purpose") or "llm",
            "prompt_tokens": int(record.get("prompt_tokens") or 0),
            "completion_tokens": int(record.get("completion_tokens") or 0),
            "cost_estimate": record.get("cost_estimate") or 0,
            "attempt": int(record.get("attempt") or 1),
            "ok": bool(record.get("ok")),
            "error": record.get("error"),
            "prompt_sha": record.get("prompt_sha"),
            "episode_id": record.get("episode_id"),
            "created_at": now,
            "updated_at": now,
        }
        try:
            with engine.begin() as connection:
                connection.execute(llm_calls.insert().values(**payload))
        except Exception:  # pragma: no cover - logging must never break a call
            logger.warning("failed to persist llm_call record", exc_info=True)

    return log


if __name__ == "__main__":  # pragma: no cover
    from app.config import load_settings

    initialize_database(load_settings())
    print("M1 schema initialized.")
