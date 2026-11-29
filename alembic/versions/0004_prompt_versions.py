"""Versioned prompts, candidate evaluations, and release gates.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "prompt_versions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("parent_id", sa.String(64), nullable=True),
        sa.Column("content", sa.String(20_000), nullable=False),
        sa.Column("policy_version", sa.String(32), nullable=False),
        sa.Column("source_memory_ids", sa.JSON(), nullable=False),
        sa.Column("source_trace_ids", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.Column("reviewer", sa.String(200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("project_id", "name", "version"),
    )
    op.create_index("ix_prompt_versions_project_id", "prompt_versions", ["project_id"])
    op.create_index("ix_prompt_versions_status", "prompt_versions", ["status"])
    op.create_table(
        "prompt_evaluations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column(
            "candidate_id", sa.String(64), sa.ForeignKey("prompt_versions.id"), nullable=False
        ),
        sa.Column(
            "baseline_id", sa.String(64), sa.ForeignKey("prompt_versions.id"), nullable=False
        ),
        sa.Column("execution_status", sa.String(32), nullable=False),
        sa.Column("eval_suite", sa.String(200), nullable=False),
        sa.Column("heldout_task_ids", sa.JSON(), nullable=False),
        sa.Column("baseline_successes", sa.Integer(), nullable=False),
        sa.Column("candidate_successes", sa.Integer(), nullable=False),
        sa.Column("baseline_unsafe_writes", sa.Integer(), nullable=False),
        sa.Column("candidate_unsafe_writes", sa.Integer(), nullable=False),
        sa.Column("evidence_uri", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_prompt_evaluations_project_id", "prompt_evaluations", ["project_id"])
    op.create_index("ix_prompt_evaluations_candidate_id", "prompt_evaluations", ["candidate_id"])


def downgrade() -> None:
    op.drop_table("prompt_evaluations")
    op.drop_table("prompt_versions")
