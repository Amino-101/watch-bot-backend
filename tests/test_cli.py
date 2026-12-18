"""The database copy used to move from SQLite to Postgres."""

import pytest
from sqlalchemy import func, insert, select

from app.cli import _copy
from app.core.database import Base, build_engine
from app.models import Organization, User


async def _fresh(path) -> object:
    engine = build_engine(url=f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine


async def test_copy_moves_every_row(tmp_path):
    source, target = await _fresh(tmp_path / "a.db"), await _fresh(tmp_path / "b.db")
    async with source.begin() as conn:
        await conn.execute(insert(Organization), [{"name": "Acme", "company": "Acme"}])
        await conn.execute(insert(User), [{"email": "a@example.com", "full_name": "A", "role": "admin", "password_hash": "x"}])
    await _copy(source, target)
    async with target.connect() as conn:
        assert await conn.scalar(select(func.count()).select_from(Organization.__table__)) == 1
        assert await conn.scalar(select(User.email)) == "a@example.com"
    with pytest.raises(SystemExit, match="already has rows"):
        await _copy(source, target)  # never into a non-empty database
    await source.dispose()
    await target.dispose()


async def test_copy_refuses_values_postgres_would_reject(tmp_path):
    source, target = await _fresh(tmp_path / "a.db"), await _fresh(tmp_path / "b.db")
    async with source.begin() as conn:  # SQLite accepts the over-long name; Postgres would not
        await conn.execute(insert(Organization), [{"name": "x" * 300, "company": "Acme"}])
    with pytest.raises(SystemExit, match="organizations.name"):
        await _copy(source, target)
    async with target.connect() as conn:
        assert await conn.scalar(select(func.count()).select_from(Organization.__table__)) == 0
    await source.dispose()
    await target.dispose()
