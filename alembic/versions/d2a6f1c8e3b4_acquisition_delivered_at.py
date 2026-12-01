"""Record when an acquisition request was first seen delivered.

Revision ID: d2a6f1c8e3b4
Revises: c4d8e2f6a1b3
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa

revision = "d2a6f1c8e3b4"
down_revision = "c4d8e2f6a1b3"
branch_labels = None
depends_on = None

_TABLE = "acquisition_requests"


def upgrade() -> None:
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    if "delivered_at" not in existing:
        op.add_column(_TABLE, sa.Column("delivered_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    if "delivered_at" in existing:
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column("delivered_at")
