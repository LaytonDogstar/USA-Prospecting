"""person target tier, verification level and notes (the contact targeting framework)

Revision ID: 0011
Revises: 0010
"""
from alembic import op
import sqlalchemy as sa

revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('person', sa.Column('target_tier', sa.Integer(), nullable=True))
    op.add_column('person', sa.Column('verification', sa.String(length=12), nullable=True))
    op.add_column('person', sa.Column('contact_notes', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('person', 'contact_notes')
    op.drop_column('person', 'verification')
    op.drop_column('person', 'target_tier')
