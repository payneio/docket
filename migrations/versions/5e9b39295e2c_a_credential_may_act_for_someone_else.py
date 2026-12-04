"""a credential may act for someone else

Revision ID: 5e9b39295e2c
Revises: f3b8c1d27a95
Create Date: 2026-12-04 19:36:26.000000

Additive, empty by default: every credential issued before this acts for its
own party only, which is what the register enforced in practice everywhere
except `accountable`, where it enforced nothing.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '5e9b39295e2c'
down_revision = 'f3b8c1d27a95'
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ('credentials', 'enrolments'):
        op.add_column(
            table,
            sa.Column(
                'acts_for', postgresql.ARRAY(sa.Text()), nullable=False, server_default='{}',
            ),
            schema='docket',
        )


def downgrade() -> None:
    for table in ('enrolments', 'credentials'):
        op.drop_column(table, 'acts_for', schema='docket')
