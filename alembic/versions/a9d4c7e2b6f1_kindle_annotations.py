"""Add stock Kindle annotation-spoke bookkeeping.

Revision ID: a9d4c7e2b6f1
Revises: f9c2a6e1d4b7
"""
from alembic import op
import sqlalchemy as sa

revision = "a9d4c7e2b6f1"
down_revision = "f9c2a6e1d4b7"
branch_labels = None
depends_on = None

_TABLE = "koreader_annotations"
_INDEX = "ix_koreader_annotations_kindle_annotation_id"
_COLUMNS = (
    ("kindle_annotation_id", sa.String),
    ("kindle_note_id", sa.String),
    ("kindle_version", sa.BigInteger),
    ("kindle_synced_at", sa.DateTime),
    ("kindle_binding", sa.String),
    ("kindle_pending", sa.String),
)


def upgrade() -> None:
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    for name, kind in _COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, kind(), nullable=True))
    indexes = {idx["name"] for idx in sa.inspect(op.get_bind()).get_indexes(_TABLE)}
    if _INDEX not in indexes:
        op.create_index(_INDEX, _TABLE, ["kindle_annotation_id"])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
    with op.batch_alter_table(_TABLE) as batch:
        for name, _ in reversed(_COLUMNS):
            batch.drop_column(name)

