"""External judge calibrations on HISTORICAL EXTERNAL AGENT TRAJECTORIES (additive only).

Revision ID: 0008

Two new tables; no existing table is altered, updated or deleted from. Downgrade drops only these
two tables. Rows describe recorded third-party agent runs scored by their own hidden tests, never
ARGUS executions, so they are kept out of telemetry, guard decisions and LEARN imports.
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

PROVENANCE = "HISTORICAL_EXTERNAL_AGENT_TRAJECTORIES"


def upgrade() -> None:
    op.create_table(
        "external_judge_calibrations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("provenance", sa.String(48), nullable=False),
        sa.Column("dataset", sa.String(200), nullable=False),
        sa.Column("dataset_revision", sa.String(64), nullable=False),
        sa.Column("stage", sa.Integer(), nullable=False),
        sa.Column("judge_model", sa.String(80), nullable=False),
        sa.Column("rubric_version", sa.String(40), nullable=False),
        sa.Column("rubric_sha256", sa.String(64), nullable=False),
        sa.Column("plan_sha256", sa.String(64), nullable=False),
        sa.Column("analysis_sha256", sa.String(64), nullable=False),
        sa.Column("judgments_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "analysis_sha256"),
        sa.CheckConstraint(
            f"provenance = '{PROVENANCE}'", name="ck_external_judge_calibrations_provenance"
        ),
    )
    op.create_index(
        "ix_external_judge_calibrations_project_id", "external_judge_calibrations", ["project_id"]
    )
    op.create_table(
        "external_judge_cases",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "calibration_id",
            sa.String(64),
            sa.ForeignKey("external_judge_calibrations.id"),
            nullable=False,
        ),
        sa.Column("row_idx", sa.Integer(), nullable=False),
        sa.Column("instance_id", sa.String(200), nullable=False),
        sa.Column("split", sa.String(16), nullable=False),
        sa.Column("benchmark_failure", sa.Boolean(), nullable=False),
        sa.Column("judge_failure", sa.Boolean(), nullable=True),
        sa.Column("excluded_reason", sa.String(40), nullable=True),
        sa.Column("judge_reason", sa.String(400), nullable=True),
        sa.Column("turns_total", sa.Integer(), nullable=True),
        sa.Column("truncated", sa.Boolean(), nullable=True),
        sa.UniqueConstraint("calibration_id", "row_idx"),
    )
    op.create_index(
        "ix_external_judge_cases_calibration_id", "external_judge_cases", ["calibration_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_external_judge_cases_calibration_id", table_name="external_judge_cases")
    op.drop_table("external_judge_cases")
    op.drop_index(
        "ix_external_judge_calibrations_project_id", table_name="external_judge_calibrations"
    )
    op.drop_table("external_judge_calibrations")
