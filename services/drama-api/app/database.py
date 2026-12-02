"""Connection and repeatable M0 schema bootstrap (no business operations)."""

from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import URL, create_engine
from sqlalchemy.pool import NullPool

from app.config import Settings, load_settings

SCHEMA_PATH = next(
    (
        parent / "db/schema.sql"
        for parent in Path(__file__).resolve().parents
        if (parent / "db/schema.sql").is_file()
    ),
    Path("/app/db/schema.sql"),
)


@contextmanager
def connect(settings: Settings):
    url = URL.create(
        "postgresql+psycopg",
        host=settings.db_host,
        port=settings.db_port,
        database=settings.postgres_db,
        username=settings.postgres_user,
        password=settings.postgres_password.get_secret_value(),
    )
    engine = create_engine(url, connect_args={"connect_timeout": 5}, poolclass=NullPool)
    try:
        proxy = engine.raw_connection()
        try:
            # The bootstrap script uses psycopg's multi-statement SQL support.
            yield proxy.driver_connection
            proxy.commit()
        except BaseException:
            proxy.rollback()
            raise
        finally:
            proxy.close()
    finally:
        engine.dispose()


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
