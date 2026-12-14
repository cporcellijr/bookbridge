"""Server-side dashboard sessions so sign-out revokes the cookie.

Revision ID: s31a20261214
Revises: a9d4c7e2b6f1
Create Date: 2026-12-14
"""
from alembic import op
import sqlalchemy as sa

revision = "s31a20261214"
down_revision = "a9d4c7e2b6f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "dashboard_sessions" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "dashboard_sessions",
            sa.Column("sid", sa.String(length=64), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_dashboard_sessions_user_id", "dashboard_sessions", ["user_id"])


def downgrade() -> None:
    if "dashboard_sessions" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("dashboard_sessions")
