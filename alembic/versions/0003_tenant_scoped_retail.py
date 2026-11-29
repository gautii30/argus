"""Scope retail customers and orders to a project.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TABLES = ("customers", "orders")


def upgrade() -> None:
    bind = op.get_bind()
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("project_id", sa.String(64), nullable=True))
    # Pre-tenancy fixtures belonged to the single seeded project.
    owner = bind.execute(sa.text("SELECT id FROM projects ORDER BY created_at LIMIT 1")).scalar()
    for table in TABLES:
        orphaned = bind.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar()
        if orphaned and owner is None:
            raise RuntimeError(f"Cannot assign existing {table} rows to a project: none exist")
        if owner is not None:
            bind.execute(sa.text(f"UPDATE {table} SET project_id = :owner"), {"owner": owner})
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.alter_column("project_id", existing_type=sa.String(64), nullable=False)
            batch.create_foreign_key(f"fk_{table}_project_id", "projects", ["project_id"], ["id"])
            batch.create_index(f"ix_{table}_project_id", ["project_id"])


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_index(f"ix_{table}_project_id")
            batch.drop_constraint(f"fk_{table}_project_id", type_="foreignkey")
            batch.drop_column("project_id")
