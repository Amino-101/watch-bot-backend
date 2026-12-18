"""organizations and analysis runs

Everything now belongs to an organization. The single baseline row becomes the first organization
(with every existing competitor and item), and on-demand analysis runs replace scans, period
reports and the schedule.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-17

"""
import json
import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 0001 created these unique constraints without names; this names them so batch mode can drop them.
_NAMING = {"uq": "uq_%(table_name)s_%(column_0_name)s"}


def upgrade() -> None:
    op.create_table(
        'organizations',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('company', sa.String(length=200), nullable=False),
        sa.Column('website', sa.String(length=500), nullable=True),
        sa.Column('market', sa.String(length=300), server_default='', nullable=False),
        sa.Column('offering', sa.Text(), server_default='', nullable=False),
        sa.Column('strengths', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('segments', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('themes', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('our_terms', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('playbook', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('name'),
    )

    conn = op.get_bind()
    has_data = conn.execute(sa.text("SELECT COUNT(*) FROM competitors")).scalar() or 0
    baseline = conn.execute(
        sa.text("SELECT company, positioning, differentiators, playbook, watch_terms, focus_areas, target_segments FROM baseline")
    ).first()
    org_id = None
    if has_data or baseline:
        org_id = uuid.uuid4()
        company = (baseline.company if baseline else None) or "My company"
        load = lambda v: json.loads(v) if isinstance(v, str) else (v or [])  # noqa: E731
        # A typed table, so ids and JSON are bound the right way on SQLite and Postgres alike.
        orgs = sa.table(
            'organizations',
            sa.column('id', sa.Uuid()),
            sa.column('name', sa.String()),
            sa.column('company', sa.String()),
            sa.column('website', sa.String()),
            sa.column('market', sa.String()),
            sa.column('offering', sa.Text()),
            *(sa.column(c, sa.JSON()) for c in ('strengths', 'segments', 'themes', 'our_terms', 'playbook')),
        )
        conn.execute(
            orgs.insert().values(
                id=org_id,
                name=company,
                company=company,
                website=None,
                market="",
                offering=baseline.positioning if baseline else "",
                strengths=load(baseline.differentiators) if baseline else [],
                segments=load(baseline.target_segments) if baseline else [],
                themes=load(baseline.focus_areas) if baseline else [],
                our_terms=load(baseline.watch_terms) if baseline else [],
                playbook=load(baseline.playbook) if baseline else [],
            )
        )
    with op.batch_alter_table('competitors', naming_convention=_NAMING) as b:
        b.add_column(sa.Column('organization_id', sa.Uuid(), nullable=True))
    if org_id:
        competitors = sa.table('competitors', sa.column('organization_id', sa.Uuid()))
        conn.execute(competitors.update().values(organization_id=org_id))
    with op.batch_alter_table('competitors', naming_convention=_NAMING) as b:
        b.drop_constraint(_unique_name(conn, 'competitors', ['name']), type_='unique')
        b.alter_column('organization_id', existing_type=sa.Uuid(), nullable=False)
        b.create_unique_constraint('uq_competitors_org_name', ['organization_id', 'name'])
        b.create_foreign_key('fk_competitors_organization_id', 'organizations', ['organization_id'], ['id'], ondelete='CASCADE')
        b.create_index('ix_competitors_organization_id', ['organization_id'], unique=False)

    with op.batch_alter_table('intel_items', naming_convention=_NAMING) as b:
        b.add_column(sa.Column('organization_id', sa.Uuid(), nullable=True))
    conn.execute(sa.text("UPDATE intel_items SET organization_id = (SELECT organization_id FROM competitors WHERE competitors.id = intel_items.competitor_id)"))
    # Items are re-analysed in the new format; old signal values (hot/warm/noted) mean nothing now.
    items = sa.table('intel_items', *(sa.column(c) for c in ('signal', 'signal_override', 'threat', 'kind', 'analysis', 'analysis_version')), sa.column('flags', sa.JSON()))
    conn.execute(items.update().values(signal=None, signal_override=None, threat=None, kind=None, analysis=None, analysis_version=None, flags=[]))
    with op.batch_alter_table('intel_items', naming_convention=_NAMING) as b:
        b.drop_constraint(_unique_name(conn, 'intel_items', ['url_key']), type_='unique')
        b.alter_column('organization_id', existing_type=sa.Uuid(), nullable=False)
        b.alter_column('competitor_id', existing_type=sa.Uuid(), nullable=True)
        b.create_unique_constraint('uq_intel_items_org_url', ['organization_id', 'url_key'])
        b.create_foreign_key('fk_intel_items_organization_id', 'organizations', ['organization_id'], ['id'], ondelete='CASCADE')
        b.create_index('ix_intel_items_organization_id', ['organization_id'], unique=False)

    op.create_table(
        'analysis_runs',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('organization_id', sa.Uuid(), nullable=False),
        sa.Column('preset', sa.String(length=20), nullable=False),
        sa.Column('period_label', sa.String(length=100), nullable=False),
        sa.Column('period_start', sa.DateTime(timezone=True), nullable=False),
        sa.Column('period_end', sa.DateTime(timezone=True), nullable=False),
        sa.Column('filters', sa.JSON(), nullable=False),
        sa.Column('refresh_sources', sa.Boolean(), nullable=False),
        sa.Column('web_search', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('phase', sa.String(length=20), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('sources_total', sa.Integer(), nullable=False),
        sa.Column('sources_done', sa.Integer(), nullable=False),
        sa.Column('sources_failed', sa.Integer(), nullable=False),
        sa.Column('items_found', sa.Integer(), nullable=False),
        sa.Column('items_new', sa.Integer(), nullable=False),
        sa.Column('items_baseline', sa.Integer(), nullable=False),
        sa.Column('sweep_new', sa.Integer(), nullable=False),
        sa.Column('to_analyze', sa.Integer(), nullable=False),
        sa.Column('analyzed', sa.Integer(), nullable=False),
        sa.Column('analyze_failed', sa.Integer(), nullable=False),
        sa.Column('log', sa.JSON(), nullable=False),
        sa.Column('notes', sa.JSON(), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('content', sa.JSON(), nullable=True),
        sa.Column('stats', sa.JSON(), nullable=False),
        sa.Column('model', sa.String(length=200), nullable=True),
        sa.Column('prompt_version', sa.String(length=40), nullable=True),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('analysis_runs') as b:
        b.create_index('ix_analysis_runs_organization_id', ['organization_id'], unique=False)
        b.create_index('ix_analysis_runs_status', ['status'], unique=False)
        b.create_index('ix_analysis_runs_created_at', ['created_at'], unique=False)

    op.drop_table('reports')
    op.drop_table('scan_runs')
    op.drop_table('schedule_config')
    op.drop_table('baseline')


def _unique_name(conn, table: str, columns: list[str]) -> str:
    """0001 left these unique constraints unnamed. SQLite's table rebuild names them by the naming
    convention; Postgres named them itself (competitors_name_key), so look the name up."""
    if conn.dialect.name == "sqlite":
        return f"uq_{table}_{columns[0]}"
    for uc in sa.inspect(conn).get_unique_constraints(table):
        if uc["column_names"] == columns:
            return uc["name"]
    raise RuntimeError(f"No unique constraint on {table}({', '.join(columns)})")


def downgrade() -> None:
    raise NotImplementedError("0002 cannot be undone; restore the database from a backup instead.")
