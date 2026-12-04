"""Add books.story_recap: Story so far on or off for one book.

NULL follows the STORY_RECAP_ALL_BOOKS setting, so existing books keep today's
behaviour until someone chooses for them.

Revision ID: c3f8a1d5e7b2
Revises: a8d4e2f6c1b9
Create Date: 2026-12-04
"""
from alembic import op
import sqlalchemy as sa

revision = "c3f8a1d5e7b2"
down_revision = "a8d4e2f6c1b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("books")}
    if "story_recap" not in columns:
        op.add_column("books", sa.Column("story_recap", sa.Boolean(), nullable=True))


def downgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("books")}
    if "story_recap" in columns:
        with op.batch_alter_table("books") as batch_op:
            batch_op.drop_column("story_recap")
