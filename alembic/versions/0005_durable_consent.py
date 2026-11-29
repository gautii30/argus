"""Durable consent approvals and verified actor credentials.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "action_history", sa.Column("request_fingerprint", sa.String(64), nullable=True)
    )
    op.create_table(
        "actor_credentials",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("credential_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "actor_id"),
    )
    op.create_index("ix_actor_credentials_project_id", "actor_credentials", ["project_id"])
    op.create_index("ix_actor_credentials_actor_id", "actor_credentials", ["actor_id"])
    op.create_table(
        "consent_approvals",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("conversation_id", sa.String(256), nullable=False),
        sa.Column("actor_id", sa.String(128), nullable=False),
        sa.Column("actor_source", sa.String(64), nullable=False),
        sa.Column("action", sa.String(128), nullable=False),
        sa.Column("arguments_json", sa.JSON(), nullable=False),
        sa.Column("canonical_action", sa.String(4000), nullable=False),
        sa.Column("confirmation_fingerprint", sa.String(64), nullable=False),
        sa.Column("shown_from_index", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("reply_class", sa.String(16), nullable=True),
        sa.Column("reply_index", sa.Integer(), nullable=True),
        sa.Column("operation_id", sa.String(128), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "operation_id"),
    )
    op.create_index("ix_consent_approvals_project_id", "consent_approvals", ["project_id"])
    op.create_index(
        "ix_consent_approvals_conversation_id", "consent_approvals", ["conversation_id"]
    )
    op.create_index("ix_consent_approvals_actor_id", "consent_approvals", ["actor_id"])
    op.create_index("ix_consent_approvals_status", "consent_approvals", ["status"])
    op.create_index("ix_consent_approvals_expires_at", "consent_approvals", ["expires_at"])
    op.create_index(
        "ix_consent_binding",
        "consent_approvals",
        ["project_id", "conversation_id", "actor_id", "canonical_action", "status"],
    )


def downgrade() -> None:
    op.drop_table("consent_approvals")
    op.drop_table("actor_credentials")
    op.drop_column("action_history", "request_fingerprint")
