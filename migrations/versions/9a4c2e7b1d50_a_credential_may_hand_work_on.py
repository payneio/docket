"""a credential may hand work on

Revision ID: 9a4c2e7b1d50
Revises: 5e9b39295e2c
Create Date: 2026-12-13 17:20:00.000000

Every credential issued before this keeps doing what it did: the column defaults
true on `credentials`. Tickets default false: an enrolment is how a fleet agent
gets its credential, and an agent delivers work, it does not hand it on (Paul,
2026-12-13). Turning it off for credentials agents already hold is the owner's
act, through PUT /credentials/{id}/may_hand_on, not this migration's guess.
"""
import sqlalchemy as sa
from alembic import op

revision = '9a4c2e7b1d50'
down_revision = '5e9b39295e2c'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'credentials',
        sa.Column('may_hand_on', sa.Boolean(), nullable=False, server_default=sa.true()),
        schema='docket',
    )
    op.add_column(
        'enrolments',
        sa.Column('may_hand_on', sa.Boolean(), nullable=False, server_default=sa.false()),
        schema='docket',
    )


def downgrade() -> None:
    op.drop_column('enrolments', 'may_hand_on', schema='docket')
    op.drop_column('credentials', 'may_hand_on', schema='docket')
