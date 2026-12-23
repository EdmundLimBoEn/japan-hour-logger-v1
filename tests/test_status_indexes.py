"""Existing databases must gain the composite indexes that /api/status needs."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from radio_logger.database.engine import create_schema, ensure_status_indexes, make_engine
from radio_logger.database.models import Base

NEW_INDEXES = {"ix_observations_receiver_timestamp", "ix_observations_japan_timestamp"}
ROOT = Path(__file__).resolve().parents[1]


def _index_names(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'observations'"
            )
        }


def _old_schema_database(path: Path, *, alembic: bool) -> None:
    """Create a database the way the previous release did, without the new indexes."""
    engine = make_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        for name in NEW_INDEXES:
            conn.execute(text(f"DROP INDEX IF EXISTS {name}"))
        if alembic:
            conn.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
            conn.execute(text("DELETE FROM alembic_version"))
            conn.execute(text("INSERT INTO alembic_version VALUES ('0002_input_cursors')"))
    engine.dispose()
    assert not (NEW_INDEXES & _index_names(path))


def _plans(path: Path) -> dict[str, str]:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    since = (now - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S.%f")
    until = now.strftime("%Y-%m-%d %H:%M:%S.%f")
    queries = {
        "latest": (
            "SELECT id FROM observations WHERE receiver_id = 'rx' "
            "ORDER BY timestamp_utc DESC, id DESC LIMIT 1",
        ),
        "japan": (
            "SELECT count(*) FROM observations WHERE timestamp_utc >= ? AND timestamp_utc < ? "
            "AND is_japan IS 1",
            (since, until),
        ),
    }
    out = {}
    with sqlite3.connect(path) as conn:
        for key, args in queries.items():
            rows = conn.execute("EXPLAIN QUERY PLAN " + args[0], args[1] if len(args) > 1 else ()).fetchall()
            out[key] = " | ".join(row[3] for row in rows)
    return out


def test_create_all_database_gains_indexes_on_start(tmp_path):
    path = tmp_path / "radio.db"
    _old_schema_database(path, alembic=False)
    before = _plans(path)
    assert "ix_observations_receiver_timestamp" not in before["latest"]
    assert "ix_observations_japan_timestamp" not in before["japan"]

    engine = make_engine(f"sqlite:///{path.as_posix()}")
    create_schema(engine)
    assert NEW_INDEXES <= _index_names(path)
    # Running again changes nothing and reports nothing new.
    assert ensure_status_indexes(engine) == []
    create_schema(engine)
    engine.dispose()

    after = _plans(path)
    assert "ix_observations_receiver_timestamp" in after["latest"]
    assert "TEMP B-TREE" not in after["latest"]
    assert "ix_observations_japan_timestamp" in after["japan"]


def test_ensure_reports_created_indexes_once(tmp_path):
    path = tmp_path / "radio.db"
    _old_schema_database(path, alembic=False)
    engine = make_engine(f"sqlite:///{path.as_posix()}")
    assert sorted(ensure_status_indexes(engine)) == sorted(NEW_INDEXES)
    assert ensure_status_indexes(engine) == []
    engine.dispose()


def test_new_database_gets_indexes_from_create_all(tmp_path):
    path = tmp_path / "radio.db"
    engine = make_engine(f"sqlite:///{path.as_posix()}")
    create_schema(engine)
    engine.dispose()
    assert NEW_INDEXES <= _index_names(path)


def test_alembic_upgrade_adds_indexes_and_is_repeatable(config, tmp_path, monkeypatch):
    path = tmp_path / "radio.db"
    _old_schema_database(path, alembic=True)
    migration_config = Config(str(ROOT / "alembic.ini"))
    migration_config.set_main_option("script_location", str(ROOT / "alembic"))
    monkeypatch.setenv("RADIO_LOGGER_DATABASE__URL", config.database.url)
    monkeypatch.chdir(tmp_path)

    command.upgrade(migration_config, "head")
    assert NEW_INDEXES <= _index_names(path)
    command.downgrade(migration_config, "0002_input_cursors")
    assert not (NEW_INDEXES & _index_names(path))
    command.upgrade(migration_config, "head")
    assert NEW_INDEXES <= _index_names(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0003_status_indexes"


def test_alembic_upgrade_accepts_indexes_already_added_by_the_app(config, tmp_path, monkeypatch):
    path = tmp_path / "radio.db"
    _old_schema_database(path, alembic=True)
    engine = make_engine(f"sqlite:///{path.as_posix()}")
    create_schema(engine)
    engine.dispose()
    migration_config = Config(str(ROOT / "alembic.ini"))
    migration_config.set_main_option("script_location", str(ROOT / "alembic"))
    monkeypatch.setenv("RADIO_LOGGER_DATABASE__URL", config.database.url)
    monkeypatch.chdir(tmp_path)
    command.upgrade(migration_config, "head")
    assert NEW_INDEXES <= _index_names(path)
