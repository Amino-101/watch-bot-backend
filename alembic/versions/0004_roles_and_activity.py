"""roles, account lockout, session expiry and the activity log

Moves WatchBot onto the shared auth package (see ARCHITECTURE.md): `users.is_admin` becomes
`users.role` (admin | marketing | executive; non-admins become marketing, who could already do
the day-to-day work), `name` becomes `full_name`, and accounts gain lockout and temporary-password
columns. Sessions gain an idle timeout (`last_seen_at`) and revocation. Existing scrypt password
hashes are kept: they still verify and are re-hashed to Argon2id at the next sign-in.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-18

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _recreate() -> str:
    # SQLite can't alter or drop columns (or add one with a CURRENT_TIMESTAMP default) in place, so its
    # tables are rebuilt; Postgres alters them in place (a rebuild would trip over the foreign keys).
    return 'always' if op.get_bind().dialect.name == 'sqlite' else 'auto'


def upgrade() -> None:
    # The role is filled from is_admin before the column is made required.
    with op.batch_alter_table('users', recreate=_recreate()) as b:
        b.alter_column('name', new_column_name='full_name', existing_type=sa.String(length=200), existing_nullable=False)
        b.add_column(sa.Column('role', sa.String(length=32), nullable=True))
        b.alter_column('password_hash', type_=sa.Text(), existing_type=sa.String(length=300), nullable=True)
        b.add_column(sa.Column('auth_provider', sa.String(length=32), server_default='local', nullable=False))
        b.add_column(sa.Column('must_change_password', sa.Boolean(), server_default=sa.false(), nullable=False))
        b.add_column(sa.Column('failed_logins', sa.Integer(), server_default='0', nullable=False))
        b.add_column(sa.Column('locked_until', sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column('password_changed_at', sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    users = sa.table('users', sa.column('role', sa.String()), sa.column('is_admin', sa.Boolean()))
    op.execute(users.update().values(role=sa.case((users.c.is_admin == sa.true(), 'admin'), else_='marketing')))
    with op.batch_alter_table('users', recreate=_recreate()) as b:
        b.alter_column('role', existing_type=sa.String(length=32), nullable=False)
        b.drop_column('is_admin')

    with op.batch_alter_table('user_sessions', recreate=_recreate()) as b:
        b.add_column(sa.Column('last_seen_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
        b.add_column(sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True))
        b.add_column(sa.Column('ip', sa.String(length=64), nullable=True))

    op.create_table(
        'activity_events',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('actor_id', sa.Uuid(), nullable=True),
        sa.Column('actor_email', sa.String(length=320), nullable=True),
        sa.Column('action', sa.String(length=64), nullable=False),
        sa.Column('target_type', sa.String(length=40), nullable=True),
        sa.Column('target_id', sa.String(length=64), nullable=True),
        sa.Column('summary', sa.String(length=500), nullable=False),
        sa.Column('details', sa.JSON(), nullable=True),
        sa.Column('ip', sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(['actor_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_activity_events_created', 'activity_events', ['created_at'])
    op.create_index('ix_activity_events_action', 'activity_events', ['action'])


def downgrade() -> None:
    op.drop_index('ix_activity_events_action', table_name='activity_events')
    op.drop_index('ix_activity_events_created', table_name='activity_events')
    op.drop_table('activity_events')

    with op.batch_alter_table('user_sessions', recreate=_recreate()) as b:
        for column in ('ip', 'revoked_at', 'last_seen_at'):
            b.drop_column(column)

    with op.batch_alter_table('users', recreate=_recreate()) as b:
        b.add_column(sa.Column('is_admin', sa.Boolean(), server_default=sa.false(), nullable=False))
    users = sa.table('users', sa.column('role', sa.String()), sa.column('is_admin', sa.Boolean()), sa.column('password_hash', sa.Text()))
    op.execute(users.update().values(is_admin=users.c.role == 'admin'))
    # Accounts without a password (single sign-on) can't exist before this revision.
    op.execute(users.update().where(users.c.password_hash.is_(None)).values(password_hash='!'))
    with op.batch_alter_table('users', recreate=_recreate()) as b:
        for column in ('updated_at', 'password_changed_at', 'locked_until', 'failed_logins', 'must_change_password', 'auth_provider', 'role'):
            b.drop_column(column)
        b.alter_column('password_hash', type_=sa.String(length=300), existing_type=sa.Text(), nullable=False)
        b.alter_column('full_name', new_column_name='name', existing_type=sa.String(length=200), existing_nullable=False)
