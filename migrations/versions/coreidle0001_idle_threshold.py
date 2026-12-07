"""Add the idle-threshold tenant setting (ADR-022).

Revision ID: coreidle0001
Revises: coretime0001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "coreidle0001"
down_revision = "coretime0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_settings",
        sa.Column(
            "idle_threshold_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("5"),
        ),
    )


def downgrade() -> None:
    op.drop_column("tenant_settings", "idle_threshold_minutes")
