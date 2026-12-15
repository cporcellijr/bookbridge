"""Add user_kindle_links: a reader's Send-to-Kindle documents paired with books.

Revision ID: f9c2a6e1d4b7
Revises: c3f8a1d5e7b2
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa

revision = "f9c2a6e1d4b7"
down_revision = "c3f8a1d5e7b2"
branch_labels = None
depends_on = None

_INDEXES = (
    ("ix_user_kindle_links_user_id", ["user_id"], {}),
    ("ix_user_kindle_links_abs_id", ["abs_id"], {}),
    ("ix_user_kindle_links_user_doc", ["user_id", "doc_id"], {"unique": True}),
    # A book syncs with at most one document per reader.
    ("ix_user_kindle_links_user_book_linked", ["user_id", "abs_id"],
     {"unique": True, "sqlite_where": sa.text("status = 'linked'")}),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "user_kindle_links" not in inspector.get_table_names():
        op.create_table(
            "user_kindle_links",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("abs_id", sa.String(length=255), sa.ForeignKey("books.abs_id", ondelete="CASCADE"), nullable=False),
            sa.Column("doc_id", sa.String(length=255), nullable=False),
            sa.Column("device_serial", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("title", sa.String(length=500), nullable=True),
            sa.Column("author", sa.String(length=500), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
    existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("user_kindle_links")}
    for name, columns, options in _INDEXES:
        if name not in existing:
            op.create_index(name, "user_kindle_links", columns, **options)


def downgrade() -> None:
    if "user_kindle_links" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("user_kindle_links")
