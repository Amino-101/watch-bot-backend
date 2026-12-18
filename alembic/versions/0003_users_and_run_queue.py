"""users, sessions, memberships, and the run queue

Sign-in (users, hashed session tokens), who may work on which organization, and the columns that
let analysis_runs act as a job queue (worker, lease). A partial unique index allows at most one
pending or running analysis per organization.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-17

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ACTIVE = sa.text("status IN ('pending', 'running')")


def upgrade() -> None:
    op.create_table(
        'users',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('email', sa.String(length=320), nullable=False),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('password_hash', sa.String(length=300), nullable=False),
        sa.Column('is_admin', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email', name='uq_users_email'),
    )
    op.create_table(
        'user_sessions',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('user_agent', sa.String(length=300), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('token_hash', name='uq_user_sessions_token_hash'),
    )
    op.create_index('ix_user_sessions_user_id', 'user_sessions', ['user_id'])
    op.create_table(
        'memberships',
        sa.Column('organization_id', sa.Uuid(), nullable=False),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('role', sa.String(length=20), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('organization_id', 'user_id'),
    )
    op.create_index('ix_memberships_user_id', 'memberships', ['user_id'])

    # Runs from before the queue existed can't be resumed by a worker.
    conn = op.get_bind()
    runs = sa.table('analysis_runs', sa.column('status', sa.String()), sa.column('phase', sa.String()), sa.column('error', sa.Text()))
    conn.execute(
        runs.update().where(runs.c.status.in_(['pending', 'running'])).values(status='failed', phase='done', error='Interrupted by the upgrade to the run queue.')
    )
    with op.batch_alter_table('analysis_runs') as b:
        b.add_column(sa.Column('requested_by', sa.Uuid(), nullable=True))
        b.add_column(sa.Column('started_at', sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column('worker_id', sa.String(length=100), nullable=True))
        b.add_column(sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True))
        b.create_foreign_key('fk_analysis_runs_requested_by', 'users', ['requested_by'], ['id'], ondelete='SET NULL')
    op.create_index('uq_analysis_runs_one_active', 'analysis_runs', ['organization_id'], unique=True, sqlite_where=_ACTIVE, postgresql_where=_ACTIVE)


def downgrade() -> None:
    op.drop_index('uq_analysis_runs_one_active', table_name='analysis_runs')
    with op.batch_alter_table('analysis_runs') as b:
        b.drop_constraint('fk_analysis_runs_requested_by', type_='foreignkey')
        for column in ('lease_expires_at', 'worker_id', 'started_at', 'requested_by'):
            b.drop_column(column)
    op.drop_index('ix_memberships_user_id', table_name='memberships')
    op.drop_table('memberships')
    op.drop_index('ix_user_sessions_user_id', table_name='user_sessions')
    op.drop_table('user_sessions')
    op.drop_table('users')
