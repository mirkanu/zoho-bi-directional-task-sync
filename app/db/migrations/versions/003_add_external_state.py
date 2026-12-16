"""add sync_state.external_state

Revision ID: 003_add_external_state
Revises: 002_add_provider_column
Create Date: 2026-12-16

Records the last observed provider state (active / completed / trashed) for a
linked pair, so that "the Nirvana twin was completed and later removed" stays
distinguishable from "the Nirvana twin was never seen again". The column is
NOT NULL with a server default, so the ALTER backfills every existing row to
'active' in the same statement.
"""
from alembic import op
import sqlalchemy as sa

revision = "003_add_external_state"
down_revision = "002_add_provider_column"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sync_state",
        sa.Column(
            "external_state",
            sa.String(length=16),
            nullable=False,
            server_default="active",
        ),
    )
    op.create_check_constraint(
        "ck_sync_state_external_state",
        "sync_state",
        "external_state IN ('active', 'completed', 'trashed')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_sync_state_external_state", "sync_state", type_="check")
    op.drop_column("sync_state", "external_state")
