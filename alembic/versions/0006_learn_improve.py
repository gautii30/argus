"""LEARN/IMPROVE: run imports, failure findings, reviewer credentials, promotion history.

Revision ID: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "reviewer_credentials",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("reviewer_id", sa.String(64), nullable=False),
        sa.Column("credential_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "reviewer_id"),
    )
    op.create_index("ix_reviewer_credentials_project_id", "reviewer_credentials", ["project_id"])
    op.create_index("ix_reviewer_credentials_reviewer_id", "reviewer_credentials", ["reviewer_id"])
    op.create_table(
        "learn_imports",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("source", sa.String(500), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("source_kind", sa.String(40), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("execution_status", sa.String(40), nullable=False),
        sa.Column("detector_version", sa.String(40), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "source_sha256"),
    )
    op.create_index("ix_learn_imports_project_id", "learn_imports", ["project_id"])
    op.create_index("ix_learn_imports_run_id", "learn_imports", ["run_id"])
    op.create_table(
        "failure_findings",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("import_id", sa.String(64), sa.ForeignKey("learn_imports.id"), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("pattern", sa.String(60), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("agent_id", sa.String(120), nullable=False),
        sa.Column("conversation_id", sa.String(120), nullable=False),
        sa.Column("task_id", sa.String(40), nullable=True),
        sa.Column("trial", sa.Integer(), nullable=True),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("outcome", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("verified_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "fingerprint"),
    )
    for column in (
        "project_id",
        "import_id",
        "pattern",
        "run_id",
        "agent_id",
        "conversation_id",
        "status",
    ):
        op.create_index(f"ix_failure_findings_{column}", "failure_findings", [column])
    op.create_table(
        "prompt_promotion_events",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("prompt_name", sa.String(80), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("from_version_id", sa.String(64), nullable=True),
        sa.Column("to_version_id", sa.String(64), nullable=False),
        sa.Column("evaluation_id", sa.String(64), nullable=True),
        sa.Column("reviewer_id", sa.String(64), nullable=False),
        sa.Column("note", sa.String(1000), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_prompt_promotion_events_project_id", "prompt_promotion_events", ["project_id"]
    )
    op.create_index(
        "ix_prompt_promotion_events_prompt_name", "prompt_promotion_events", ["prompt_name"]
    )


def downgrade() -> None:
    for table in (
        "prompt_promotion_events",
        "failure_findings",
        "learn_imports",
        "reviewer_credentials",
    ):
        op.drop_table(table)
