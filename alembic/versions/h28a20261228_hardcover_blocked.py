"""Let a reader keep a book off Hardcover (#476).

Revision ID: h28a20261228
Revises: p34a20261223
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa

revision = "h28a20261228"
down_revision = "p34a20261223"
branch_labels = None
depends_on = None


def upgrade() -> None:
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("user_books")}
    if "hardcover_blocked" not in existing:
        op.add_column("user_books", sa.Column("hardcover_blocked", sa.Boolean(), nullable=True))


def downgrade() -> None:
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("user_books")}
    if "hardcover_blocked" in existing:
        op.drop_column("user_books", "hardcover_blocked")
