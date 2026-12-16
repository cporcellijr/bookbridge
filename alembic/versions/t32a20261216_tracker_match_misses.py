"""Persist catalog-level tracker automatch misses.

Revision ID: t32a20261216
Revises: s31a20261214
Create Date: 2026-12-16
"""
from alembic import op
import sqlalchemy as sa

revision = "t32a20261216"
down_revision = "s31a20261214"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "tracker_match_misses" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "tracker_match_misses",
            sa.Column("tracker", sa.String(32), primary_key=True),
            sa.Column("abs_id", sa.String(255), sa.ForeignKey("books.abs_id", ondelete="CASCADE"), primary_key=True),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("missed_at", sa.Float(), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
        )


def downgrade() -> None:
    if "tracker_match_misses" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("tracker_match_misses")
