"""Add agent_threads: which team owns a conversation thread.

Revision ID: 20261230_agent_threads
Revises: 20260909_token_disp_name
Create Date: 2026-12-30

The first run of a thread decides its owner. Threads that already have runs of
several teams go to the team that started them.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261230_agent_threads"
down_revision = "20260909_token_disp_name"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_threads",
        sa.Column("thread_id", sa.String(length=255), primary_key=True),  # pragma: allowlist secret
        sa.Column("org_id", sa.String(length=64), nullable=False),
        sa.Column("team_node_id", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),  # pragma: allowlist secret
    )
    op.execute(
        """
        INSERT INTO agent_threads (thread_id, org_id, team_node_id, created_at)
        SELECT DISTINCT ON (correlation_id)
               correlation_id, org_id, team_node_id, started_at
        FROM agent_runs
        WHERE correlation_id IS NOT NULL AND team_node_id IS NOT NULL
        ORDER BY correlation_id, started_at
        """
    )


def downgrade() -> None:
    op.drop_table("agent_threads")
