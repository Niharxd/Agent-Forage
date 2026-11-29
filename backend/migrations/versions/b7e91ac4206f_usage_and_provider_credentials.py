"""Add execution usage and encrypted workspace credentials."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b7e91ac4206f"
down_revision: Union[str, Sequence[str], None] = ("a6c21f4d8e30", "4a81b91d6c20")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "provider_credentials",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "provider", name="uq_provider_credential_workspace"),
    )
    op.create_index(
        "ix_provider_credentials_workspace_id", "provider_credentials", ["workspace_id"]
    )
    op.create_table(
        "execution_usage",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column(
            "state", sa.String(length=20), server_default=sa.text("'attempted'"), nullable=False
        ),
        sa.Column("provider", sa.String(length=50), nullable=True),
        sa.Column("idempotency_key_hash", sa.String(length=64), nullable=True),
        sa.Column("lease_id", sa.Uuid(), nullable=True),
        sa.Column("lease_acquired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_input_tokens", sa.Integer(), nullable=True),
        sa.Column("provider_output_tokens", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["execution_id"], ["workflow_executions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("execution_id", name="uq_execution_usage_execution"),
        sa.UniqueConstraint("lease_id", name="uq_execution_usage_lease_id"),
        sa.UniqueConstraint(
            "workspace_id",
            "idempotency_key_hash",
            name="uq_usage_workspace_idempotency_key",
        ),
    )
    op.create_index("ix_execution_usage_workspace_id", "execution_usage", ["workspace_id"])
    op.create_index("ix_execution_usage_user_id", "execution_usage", ["user_id"])
    op.create_index("ix_execution_usage_lease_expires_at", "execution_usage", ["lease_expires_at"])
    op.create_table(
        "credential_rate_limits",
        sa.Column("actor_key", sa.String(length=80), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("actor_key"),
    )
    op.create_table(
        "workflow_preparation_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key_hash", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["execution_id"], ["workflow_executions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "workspace_id",
            "actor_id",
            "idempotency_key_hash",
            name="uq_preparation_request_workspace_actor_key",
        ),
    )
    op.create_index(
        "ix_workflow_preparation_requests_workspace_id",
        "workflow_preparation_requests",
        ["workspace_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_workflow_preparation_requests_workspace_id",
        table_name="workflow_preparation_requests",
    )
    op.drop_table("workflow_preparation_requests")
    op.drop_table("credential_rate_limits")
    op.drop_index("ix_execution_usage_user_id", table_name="execution_usage")
    op.drop_index("ix_execution_usage_workspace_id", table_name="execution_usage")
    op.drop_index("ix_execution_usage_lease_expires_at", table_name="execution_usage")
    op.drop_table("execution_usage")
    op.drop_index("ix_provider_credentials_workspace_id", table_name="provider_credentials")
    op.drop_table("provider_credentials")
