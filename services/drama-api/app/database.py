"""Connection and repeatable M0 schema bootstrap (no business operations)."""

from pathlib import Path

import psycopg

from app.config import Settings, load_settings

SCHEMA_PATH = next(
    (
        parent / "db/schema.sql"
        for parent in Path(__file__).resolve().parents
        if (parent / "db/schema.sql").is_file()
    ),
    Path("/app/db/schema.sql"),
)


def connect(settings: Settings):
    return psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        dbname=settings.postgres_db,
        user=settings.postgres_user,
        password=settings.postgres_password.get_secret_value(),
        connect_timeout=5,
    )


def initialize_database(settings: Settings) -> None:
    with connect(settings) as connection:
        # Serialize concurrent application startups; DDL commits atomically.
        connection.execute("SELECT pg_advisory_xact_lock(730001)")
        connection.execute(SCHEMA_PATH.read_text(encoding="utf-8"))


def check_database(settings: Settings) -> bool:
    with connect(settings) as connection:
        return connection.execute("SELECT 1").fetchone() == (1,)


if __name__ == "__main__":
    initialize_database(load_settings())
    print("M0 schema initialized.")
