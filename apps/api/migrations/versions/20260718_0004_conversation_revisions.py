"""Add conversation revision guards and explicit Agent waiting states.

Revision ID: 20260718_0004
Revises: 20260718_0003
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20260718_0004"
down_revision = "20260718_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversations", sa.Column("revision", sa.Integer(), nullable=False, server_default="0")
    )
    with op.batch_alter_table("agent_runs") as batch:
        batch.drop_constraint("ck_agent_runs_state", type_="check")
        batch.create_check_constraint(
            "ck_agent_runs_state",
            "state IN ('running', 'completed', 'failed', 'cancelled', 'waiting_approval', 'waiting_input')",
        )


def downgrade() -> None:
    # Older versions have no representation for paused runs.
    op.execute(
        sa.text("UPDATE agent_runs SET state='cancelled' WHERE state IN ('waiting_approval','waiting_input')")
    )
    with op.batch_alter_table("agent_runs") as batch:
        batch.drop_constraint("ck_agent_runs_state", type_="check")
        batch.create_check_constraint(
            "ck_agent_runs_state", "state IN ('running', 'completed', 'failed', 'cancelled')"
        )
    op.drop_column("conversations", "revision")
