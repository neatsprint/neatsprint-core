"""Tenant and platform agent-version policy fields (ADR-049, IMP-AGT-04)

Revision ID: coreagt0001
Revises: corelife0001
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "coreagt0001"
down_revision: str | None = "corelife0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenant_settings",
        sa.Column("min_agent_version", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "tenant_settings",
        sa.Column(
            "enforce_agent_version",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("tenant_settings", "enforce_agent_version")
    op.drop_column("tenant_settings", "min_agent_version")
