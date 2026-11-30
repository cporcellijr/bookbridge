"""Cache LLM story recaps (section summaries + characters) per book text."""

from alembic import op
import sqlalchemy as sa

revision = 'c4d8e2f6a1b3'
down_revision = 'b7e3d1a9c4f2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'story_recap_entries',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('text_key', sa.String(64), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('idx', sa.Integer(), nullable=False),
        sa.Column('start_char', sa.Integer(), nullable=True),
        sa.Column('end_char', sa.Integer(), nullable=True),
        sa.Column('model', sa.String(128), nullable=True),
        sa.Column('payload', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('text_key', 'kind', 'idx', name='uq_story_recap_entry'),
    )


def downgrade():
    op.drop_table('story_recap_entries')
