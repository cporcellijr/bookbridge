"""Remember reader-removed audiobooks for automatic linking.

Revision ID: a33a20261216
Revises: t32a20261216
"""
from alembic import op
import sqlalchemy as sa

revision = "a33a20261216"
down_revision = "t32a20261216"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "audio_autolink_removals" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "audio_autolink_removals",
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("audio_source", sa.String(50), primary_key=True),
            sa.Column("audio_source_id", sa.String(255), primary_key=True),
            sa.Column("progress_fraction_at_removal", sa.Float(), nullable=True),
            sa.Column("removed_at", sa.DateTime(), nullable=False),
        )


def downgrade() -> None:
    op.drop_table("audio_autolink_removals")
