"""Provenance (SIMULATED | LIVE | UNLABELED) on telemetry events and guard decisions.

Revision ID: 0007

Backfill is conservative: a telemetry row is SIMULATED only if its stored payload carries the
SIMULATED marker; a guard decision is SIMULATED only if a SIMULATED telemetry event shares its
project and trace. Nothing is backfilled as LIVE.
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("telemetry_events", "guard_decisions"):
        op.add_column(
            table,
            sa.Column("provenance", sa.String(16), nullable=False, server_default="UNLABELED"),
        )
        op.create_index(f"ix_{table}_provenance", table, ["provenance"])

    bind = op.get_bind()
    events = sa.table(
        "telemetry_events",
        sa.column("id", sa.String),
        sa.column("project_id", sa.String),
        sa.column("trace_id", sa.String),
        sa.column("payload", sa.JSON),
        sa.column("provenance", sa.String),
    )
    simulated = [
        row.id
        for row in bind.execute(sa.select(events.c.id, events.c.payload))
        if isinstance(row.payload, dict) and row.payload.get("simulation") == "SIMULATED"
    ]
    for start in range(0, len(simulated), 500):
        bind.execute(
            events.update()
            .where(events.c.id.in_(simulated[start : start + 500]))
            .values(provenance="SIMULATED")
        )
    decisions = sa.table(
        "guard_decisions",
        sa.column("project_id", sa.String),
        sa.column("trace_id", sa.String),
        sa.column("provenance", sa.String),
    )
    bind.execute(
        decisions.update()
        .where(
            sa.exists().where(
                events.c.project_id == decisions.c.project_id,
                events.c.trace_id == decisions.c.trace_id,
                events.c.provenance == "SIMULATED",
            )
        )
        .values(provenance="SIMULATED")
    )


def downgrade() -> None:
    for table in ("guard_decisions", "telemetry_events"):
        op.drop_index(f"ix_{table}_provenance", table_name=table)
        op.drop_column(table, "provenance")
