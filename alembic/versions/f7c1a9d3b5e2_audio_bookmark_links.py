"""Add audio_bookmark_links (audio bookmark to ebook highlight tracking).

Revision ID: f7c1a9d3b5e2
Revises: e5b9c3a7d1f8
Create Date: 2026-12-02
"""
from alembic import op
import sqlalchemy as sa

revision = "f7c1a9d3b5e2"
down_revision = "e5b9c3a7d1f8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    state_columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("koreader_annotation_device_state")}
    if "key_observed" not in state_columns:
        op.add_column("koreader_annotation_device_state", sa.Column(
            "key_observed", sa.Boolean(), nullable=False, server_default=sa.false()))
    if "audio_bookmark_links" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "audio_bookmark_links",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("direction", sa.String(32), nullable=False),
        sa.Column("remote_book_id", sa.String(255), nullable=False),
        sa.Column("remote_bookmark_id", sa.String(255), nullable=False),
        sa.Column("abs_id", sa.String(255), nullable=True),
        sa.Column("doc_md5", sa.String(32), nullable=True),
        sa.Column("ann_key", sa.String(32), nullable=True),
        sa.Column("position_ms", sa.Integer(), nullable=True),
        sa.Column("title", sa.String(500), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("user_id", "provider", "direction", "remote_bookmark_id",
                            name="uq_audio_bookmark_link_identity"),
    )
    op.create_index("ix_audio_bookmark_links_user_id", "audio_bookmark_links", ["user_id"])
    op.create_index("ix_audio_bookmark_links_remote_book_id", "audio_bookmark_links", ["remote_book_id"])


def downgrade() -> None:
    if "audio_bookmark_links" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("audio_bookmark_links")
    state_columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("koreader_annotation_device_state")}
    if "key_observed" in state_columns:
        op.drop_column("koreader_annotation_device_state", "key_observed")
