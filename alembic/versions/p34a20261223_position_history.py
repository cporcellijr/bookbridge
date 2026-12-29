"""Keep the places each reader's book has been (#716).

Revision ID: p34a20261223
Revises: a33a20261216
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "p34a20261223"
down_revision = "a33a20261216"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "position_history" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "position_history",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("abs_id", sa.String(255), sa.ForeignKey("books.abs_id", ondelete="CASCADE"), nullable=False),
            sa.Column("kind", sa.String(20), nullable=False),
            sa.Column("leader_client", sa.String(50), nullable=True),
            sa.Column("started_at", sa.Float(), nullable=False),
            sa.Column("recorded_at", sa.Float(), nullable=False),
            sa.Column("percentage", sa.Float(), nullable=False),
            sa.Column("audio_ts", sa.Float(), nullable=True),
            sa.Column("positions_json", sa.Text(), nullable=False),
            sa.Column("hold_json", sa.Text(), nullable=True),
        )
        op.create_index("ix_position_history_user_book", "position_history", ["user_id", "abs_id", "id"])


def downgrade() -> None:
    if "position_history" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("position_history")
