"""Run explicitly against a real database; all test data is rolled back."""

import psycopg
import pytest

from app.config import load_settings
from app.database import connect, initialize_database


def test_schema_bootstrap_and_constraints():
    settings = load_settings()
    initialize_database(settings)
    initialize_database(settings)
    with connect(settings) as connection:
        try:
            tables = connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
            names = {row[0] for row in tables}
            required = {"projects", "characters", "episodes", "shots", "assets", "llm_calls"}
            assert required <= names
            for table in required:
                columns = connection.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = %s",
                    (table,),
                ).fetchall()
                assert {"created_at", "updated_at"} <= {row[0] for row in columns}
            project = connection.execute(
                "INSERT INTO projects(title) VALUES ('M0 test') RETURNING id"
            ).fetchone()[0]
            episode = connection.execute(
                "INSERT INTO episodes(project_id, episode_no) VALUES (%s, 1) RETURNING id",
                (project,),
            ).fetchone()[0]
            shot = connection.execute(
                "INSERT INTO shots(episode_id, shot_no) VALUES (%s, 1) RETURNING id",
                (episode,),
            ).fetchone()[0]
            with pytest.raises(psycopg.errors.UniqueViolation), connection.transaction():
                connection.execute(
                    "INSERT INTO shots(episode_id, shot_no) VALUES (%s, 1)", (episode,)
                )
            for column, invalid in [
                ("importance", "invalid"),
                ("render_mode", "invalid"),
                ("status", "invalid"),
                ("retry_count", -1),
                ("cost", -1),
                ("duration_sec", -1),
            ]:
                with pytest.raises(psycopg.errors.CheckViolation), connection.transaction():
                    connection.execute(
                        psycopg.sql.SQL("UPDATE shots SET {} = %s WHERE id = %s").format(
                            psycopg.sql.Identifier(column)
                        ),
                        (invalid, shot),
                    )
            with pytest.raises(psycopg.errors.ForeignKeyViolation), connection.transaction():
                connection.execute(
                    "INSERT INTO characters(project_id, name) VALUES (gen_random_uuid(), 'test')"
                )
            # Set an old timestamp explicitly; the trigger must overwrite it.
            updated = connection.execute(
                "UPDATE shots SET updated_at = '2000-01-01' WHERE id = %s RETURNING updated_at",
                (shot,),
            ).fetchone()[0]
            assert updated.year > 2000
            connection.execute("DELETE FROM projects WHERE id = %s", (project,))
            assert (
                connection.execute("SELECT id FROM shots WHERE id = %s", (shot,)).fetchone() is None
            )
        finally:
            connection.rollback()
