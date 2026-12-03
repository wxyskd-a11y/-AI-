import importlib.util

from sqlalchemy import create_engine, func, select

from app.database import SCHEMA_PATH
from app.models.tables import llm_calls, projects


def test_offline_smoke_can_run_again_with_existing_data(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RUN_LIVE", "0")
    path = SCHEMA_PATH.parent.parent / "scripts/smoke_m1.py"
    spec = importlib.util.spec_from_file_location("smoke_m1", path)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    database = tmp_path / "smoke.sqlite"
    args = ["--sqlite", str(database), "--keep-db"]

    assert smoke.main(args + ["--aspect-ratio", "16:9"]) == 0
    assert smoke.main(args + ["--aspect-ratio", "9:16", "--target-duration-sec", "120"]) == 0
    engine = create_engine(f"sqlite+pysqlite:///{database.as_posix()}")
    try:
        with engine.connect() as connection:
            assert connection.execute(select(func.count()).select_from(projects)).scalar_one() == 2
            assert connection.execute(select(func.count()).select_from(llm_calls)).scalar_one() == 6
            rows = connection.execute(select(projects)).mappings().all()
            assert {(row["aspect_ratio"], row["target_duration_sec"]) for row in rows} == {
                ("16:9", 180),
                ("9:16", 120),
            }
    finally:
        engine.dispose()
