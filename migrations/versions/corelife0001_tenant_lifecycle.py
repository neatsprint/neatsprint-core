"""Tenant lifecycle operations and tombstones.

Revision ID: corelife0001
Revises: coreidle0001

The operator tables behind docs/TENANT_LIFECYCLE.md: one row per backup/restore/purge run and one
immutable tombstone per purged tenant.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "corelife0001"
down_revision = "coreidle0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tenant_operations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="RUNNING"),
        sa.Column("step", sa.String(length=64), nullable=True),
        sa.Column("detail", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("artifact", sa.String(length=255), nullable=True),
        sa.Column("requested_by", sa.String(length=120), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_tenant_operations_tenant",
        "tenant_operations",
        ["tenant_id", "created_at"],
    )
    op.create_table(
        "tenant_tombstones",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("slug_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "purged_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("counts", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("artifact", sa.String(length=255), nullable=True),
        sa.Column("requested_by", sa.String(length=120), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("tenant_tombstones")
    op.drop_index("ix_tenant_operations_tenant", table_name="tenant_operations")
    op.drop_table("tenant_operations")
