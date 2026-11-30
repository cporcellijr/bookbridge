"""Keep KOReader's end-of-book star rating beside each device's status."""

from alembic import op
import sqlalchemy as sa

revision = 'b7e3d1a9c4f2'
down_revision = 'f4a8c2e6b1d9'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('koreader_book_status', sa.Column('rating', sa.Integer(), nullable=True))
    op.add_column('koreader_book_status', sa.Column('rating_synced', sa.Integer(), nullable=True))


def downgrade():
    with op.batch_alter_table('koreader_book_status') as batch:
        batch.drop_column('rating_synced')
        batch.drop_column('rating')
