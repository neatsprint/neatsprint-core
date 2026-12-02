"""Add the tenant date-format setting used by reports and exports.

Revision ID: coredate0001
Revises: coretime0001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "coredate0001"
down_revision = "coretime0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_settings",
        sa.Column(
            "date_format",
            sa.String(length=32),
            nullable=False,
            server_default="yyyy-MM-dd HH:mm",
        ),
    )


def downgrade() -> None:
    op.drop_column("tenant_settings", "date_format")
