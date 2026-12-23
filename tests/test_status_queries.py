from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import event, insert

from radio_logger.api.app import create_app
from radio_logger.database.engine import create_schema, make_engine, make_session_factory
from radio_logger.database.models import Observation
from radio_logger.database.repository import Repository


@pytest.mark.parametrize("schema", ["create_all", "alembic"])
@pytest.mark.parametrize("analyze", [False, True])
def test_status_skips_old_history(schema, analyze, config, runtime, tmp_path, monkeypatch):
    config.analytics.display_timezone = "Asia/Singapore"
    engine = make_engine(config.database.url)
    if schema == "alembic":
        root = Path(__file__).resolve().parents[1]
        migrations = Config(str(root / "alembic.ini"))
        migrations.set_main_option("script_location", str(root / "alembic"))
        monkeypatch.setenv("RADIO_LOGGER_DATABASE__URL", config.database.url)
        monkeypatch.chdir(tmp_path)
        command.upgrade(migrations, "head")
    else:
        create_schema(engine)

    factory = make_session_factory(engine)
    now = datetime(2026, 12, 23, 16, 5, tzinfo=timezone.utc)  # 00:05 in Singapore
    receiver = config.receiver.id

    def row(minutes, japan, rx=receiver):
        when = now + timedelta(minutes=minutes)
        return {
            "receiver_id": rx,
            "timestamp_utc": when,
            "timestamp_local": when,
            "raw_message": "CQ",
            "fingerprint": "test",
            "is_japan": japan,
        }

    with factory.begin() as session:
        for rx in (receiver, "other"):
            Repository(session).upsert_receiver(rx, rx, None, "Asia/Singapore")
        session.execute(insert(Observation), [row(-1440, True)] * 10_000)
        if analyze:
            # Statistics from a single-receiver log can outlive a receiver change.
            session.connection().exec_driver_sql("ANALYZE")
        session.execute(
            insert(Observation),
            [
                row(-15, True),  # Inclusive start of the last 15 minutes.
                row(-5, False),  # Local midnight, with a tie broken by id.
                row(-5, True),
                row(-1, False, "other"),
                row(0, False, "other"),  # Today, but outside the last 15 minutes.
                row(1, False, "other"),
                row(1435, True, "other"),  # Next local midnight.
                row(-16, False),  # Late arrival, not the latest decode.
            ],
        )

    create_schema(engine)  # Normal startup against the populated database.
    client = TestClient(create_app(config, factory, runtime))
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr("radio_logger.api.app.datetime", clock)
    # Count SQLite VM steps instead of depending on machine speed or EXPLAIN wording.
    steps = 0

    def progress():
        nonlocal steps
        steps += 1000
        return 0

    @event.listens_for(engine, "connect")
    def count_work(connection, _record):
        connection.set_progress_handler(progress, 1000)

    def status():
        nonlocal steps
        steps = 0
        result = client.get("/api/status").json()
        assert result["ok"]
        assert steps < 50_000
        return result

    for _ in range(2):
        result = status()
        assert result["last_decode"]["id"] == 10_003
        assert (result["decodes_15m"], result["japan_decodes_15m"]) == (4, 2)
        assert (result["decodes_today"], result["japan_decodes_today"]) == (5, 1)

    config.receiver.id = "new-receiver"
    assert status()["last_decode"] is None
    assert steps < 10_000  # A receiver-index scan alone exceeds this budget.

    # A receiver can be quiet while another keeps reporting.
    config.receiver.id = receiver
    with factory.begin() as session:
        session.execute(insert(Observation), [row(-2, True, "other")] * 500)
    assert status()["last_decode"]["id"] == 10_003

    config.receiver.id = "other"
    assert status()["last_decode"]["id"] == 10_007
