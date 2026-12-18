"""automatic briefs: organization schedule, run trigger and schedule key

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-24

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0005'
down_revision: Union[str, None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SCHEDULED = sa.text("schedule_key IS NOT NULL")


def upgrade() -> None:
    with op.batch_alter_table('organizations') as b:
        b.add_column(sa.Column('schedule', sa.String(length=20), server_default='off', nullable=False))
    with op.batch_alter_table('analysis_runs') as b:
        b.add_column(sa.Column('trigger', sa.String(length=20), server_default='manual', nullable=False))
        b.add_column(sa.Column('schedule_key', sa.String(length=40), nullable=True))
    op.create_index(
        'uq_analysis_runs_schedule_key', 'analysis_runs', ['organization_id', 'schedule_key'], unique=True,
        sqlite_where=_SCHEDULED, postgresql_where=_SCHEDULED,
    )


def downgrade() -> None:
    op.drop_index('uq_analysis_runs_schedule_key', table_name='analysis_runs')
    with op.batch_alter_table('analysis_runs') as b:
        b.drop_column('schedule_key')
        b.drop_column('trigger')
    with op.batch_alter_table('organizations') as b:
        b.drop_column('schedule')
