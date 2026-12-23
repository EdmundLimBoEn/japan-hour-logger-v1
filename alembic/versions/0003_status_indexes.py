"""Add composite indexes used by /api/status.

The Windows install never runs Alembic; the app adds these indexes itself on
start (see ensure_status_indexes). This migration keeps Alembic-managed
databases in step, and tolerates indexes the app already created.
"""

from alembic import op
import sqlalchemy as sa

revision = "0003_status_indexes"
down_revision = "0002_input_cursors"
branch_labels = None
depends_on = None

INDEXES = {
    "ix_observations_receiver_timestamp": ["receiver_id", "timestamp_utc"],
    "ix_observations_japan_timestamp": ["is_japan", "timestamp_utc"],
}


def _existing() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {index["name"] for index in inspector.get_indexes("observations")}


def upgrade() -> None:
    existing = _existing()
    for name, columns in INDEXES.items():
        if name not in existing:
            op.create_index(name, "observations", columns)


def downgrade() -> None:
    existing = _existing()
    for name in INDEXES:
        if name in existing:
            op.drop_index(name, table_name="observations")
