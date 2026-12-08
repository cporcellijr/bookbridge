"""Add Kavita annotation spoke bookkeeping to koreader_annotations.

Revision ID: a8d4e2f6c1b9
Revises: f7c1a9d3b5e2
Create Date: 2026-12-03
"""
from alembic import op
import sqlalchemy as sa

revision = "a8d4e2f6c1b9"
down_revision = "f7c1a9d3b5e2"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("kavita_annotation_id", sa.Integer()),
    ("kavita_version", sa.BigInteger()),
    ("kavita_synced_at", sa.DateTime()),
    ("kavita_binding", sa.String()),
    ("kavita_pending", sa.String()),
)


def upgrade() -> None:
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("koreader_annotations")}
    for name, column_type in _COLUMNS:
        if name not in existing:
            op.add_column("koreader_annotations", sa.Column(name, column_type, nullable=True))
    indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("koreader_annotations")}
    if "ix_koreader_annotations_kavita_annotation_id" not in indexes:
        op.create_index("ix_koreader_annotations_kavita_annotation_id", "koreader_annotations",
                        ["kavita_annotation_id"])


def downgrade() -> None:
    indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("koreader_annotations")}
    if "ix_koreader_annotations_kavita_annotation_id" in indexes:
        op.drop_index("ix_koreader_annotations_kavita_annotation_id", table_name="koreader_annotations")
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("koreader_annotations")}
    with op.batch_alter_table("koreader_annotations") as batch:
        for name, _ in _COLUMNS:
            if name in existing:
                batch.drop_column(name)
