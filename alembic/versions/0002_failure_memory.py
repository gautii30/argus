"""Add reviewed failure memory.

Revision ID: 0002
Revises: 0001
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "failure_memories",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("originating_trace_id", sa.String(64), nullable=False),
        sa.Column("failure_category", sa.String(80), nullable=False),
        sa.Column("relevant_situation", sa.String(1000), nullable=False),
        sa.Column("root_cause", sa.String(1000), nullable=False),
        sa.Column("validated_resolution", sa.String(1000), nullable=False),
        sa.Column("policy_version", sa.String(32), nullable=False),
        sa.Column("reviewer", sa.String(200), nullable=True),
        sa.Column("approval_status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_failure_memories_project_id", "failure_memories", ["project_id"])
    op.create_index("ix_failure_memories_originating_trace_id", "failure_memories", ["originating_trace_id"])
    op.create_index("ix_failure_memories_failure_category", "failure_memories", ["failure_category"])
    op.create_index("ix_failure_memories_policy_version", "failure_memories", ["policy_version"])
    op.create_index("ix_failure_memories_approval_status", "failure_memories", ["approval_status"])
    op.create_index(
        "ix_memory_project_status_policy",
        "failure_memories",
        ["project_id", "approval_status", "policy_version"],
    )


def downgrade() -> None:
    op.drop_table("failure_memories")

