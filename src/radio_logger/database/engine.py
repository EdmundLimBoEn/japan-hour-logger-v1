from __future__ import annotations

import logging
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool, StaticPool

from radio_logger.database.backup import sqlite_path_from_url
from radio_logger.database.models import Base, Observation

log = logging.getLogger(__name__)

# Composite indexes that /api/status needs. Databases created before these
# indexes existed keep their old schema, because create_all only creates
# missing tables, so create_schema adds any that are missing.
STATUS_INDEXES = (
    "ix_observations_receiver_timestamp",
    "ix_observations_japan_timestamp",
)


def make_engine(url: str, *, echo: bool = False) -> Engine:
    connect_args = {}
    engine_args = {}
    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 5.0
        if sqlite_path_from_url(url) is None:
            engine_args["poolclass"] = StaticPool
        else:
            # QueuePool's default cap is 5 plus 10 overflow. The dashboard and
            # ingest check out connections together, and the next checkout waits
            # 30s, then drops the decode.
            engine_args["poolclass"] = NullPool
    engine = create_engine(url, echo=echo, future=True, connect_args=connect_args, **engine_args)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _connection_record):  # type: ignore[no-untyped-def]
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=FULL")
            finally:
                cursor.close()
    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def create_schema(engine: Engine) -> None:
    Base.metadata.create_all(engine)
    ensure_status_indexes(engine)


def ensure_status_indexes(engine: Engine) -> list[str]:
    """Create the /api/status indexes that an existing database is missing.

    Safe to run on every start: an index that already exists is left alone.
    Returns the names of the indexes it created.
    """
    created: list[str] = []
    indexes = {index.name: index for index in Observation.__table__.indexes}
    with engine.connect() as conn:
        if engine.dialect.name == "sqlite":
            existing = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'observations'")
                )
            }
        else:
            from sqlalchemy import inspect

            existing = {item["name"] for item in inspect(conn).get_indexes("observations")}
        for name in STATUS_INDEXES:
            if name in existing:
                continue
            started = time.monotonic()
            log.warning(
                "Adding database index %s. On a large database this can take a minute; "
                "keep the logger window open until it finishes.",
                name,
            )
            indexes[name].create(conn, checkfirst=True)
            conn.commit()
            created.append(name)
            log.warning("Added database index %s in %.1f s.", name, time.monotonic() - started)
    return created


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def database_size_bytes(url: str) -> int | None:
    file = sqlite_path_from_url(url)
    if file is None:
        return None
    size = 0
    for path in (file, Path(f"{file}-wal"), Path(f"{file}-shm")):
        try:
            size += path.stat().st_size
        except FileNotFoundError:
            pass
    return size


def db_writable(engine: Engine) -> bool:
    try:
        with engine.connect() as conn:
            if engine.url.drivername.startswith("sqlite"):
                transaction = conn.begin()
                try:
                    conn.execute(text("UPDATE observations SET id = id WHERE 0"))
                finally:
                    transaction.rollback()
            else:
                conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
