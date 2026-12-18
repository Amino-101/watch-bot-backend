"""Admin commands that work without the web app (e.g. when nobody can sign in).

    python -m app.cli create-admin --email you@company.com --name "Your Name"
    python -m app.cli reset-password --email someone@company.com
    python -m app.cli copy-db --source sqlite+aiosqlite:///./watchbot.db --target postgresql+asyncpg://...

Passwords are asked for interactively (never put them on the command line, where they end up
in shell history). copy-db is the SQLite -> Postgres switch: see README "Moving to Postgres".
"""

import argparse
import asyncio
import getpass
import sys
from datetime import datetime

from sqlalchemy import DateTime, String, func, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.passwords import hash_password, password_problem, temporary_password
from app.auth.permissions import Role
from app.auth.sessions import revoke_user_sessions
from app.core.database import Base, SessionLocal, build_engine
from app.core.time import as_utc, utcnow
from app.models import User
from app.schemas.auth import normalize_email


def _ask_password(email: str) -> str:
    while True:
        password = getpass.getpass("Password: ")
        if problem := password_problem(password, email=email):
            print(problem)
            continue
        if getpass.getpass("Repeat it: ") != password:
            print("The two passwords differ.")
            continue
        return password


async def create_admin(email: str, name: str) -> None:
    email = normalize_email(email)
    async with SessionLocal() as db:
        existing = await db.scalar(select(User).where(User.email == email))
        if existing is not None:
            sys.exit(f"{email} already exists (role: {existing.role}). Use reset-password, or promote it in the app.")
        password = _ask_password(email)
        db.add(User(email=email, full_name=name.strip(), role=Role.ADMIN, password_hash=hash_password(password), password_changed_at=utcnow()))
        await db.commit()
    print(f"Admin {email} created. Sign in at the app's login page.")


async def reset_password(email: str) -> None:
    email = normalize_email(email)
    async with SessionLocal() as db:
        user = await db.scalar(select(User).where(User.email == email))
        if user is None:
            sys.exit(f"No account for {email}.")
        password = temporary_password()
        user.password_hash = hash_password(password)
        user.must_change_password = True
        user.failed_logins = 0
        user.locked_until = None
        user.is_active = True
        await revoke_user_sessions(db, user.id)
        await db.commit()
    print(f"Temporary password for {email}: {password}\nThey must choose a new one when they sign in.")


async def copy_db(source_url: str, target_url: str) -> None:
    """Copies every table from one database to another (normally SQLite -> Postgres).

    The target must already have the schema (`alembic upgrade head` with DATABASE_URL pointing
    at it) and be empty. Nothing is written if any value wouldn't fit the target's columns.
    """
    source, target = build_engine(url=source_url), build_engine(url=target_url)
    try:
        await _copy(source, target)
    finally:
        await source.dispose()
        await target.dispose()


async def _copy(source: AsyncEngine, target: AsyncEngine) -> None:
    tables = Base.metadata.sorted_tables  # parents before children, so foreign keys hold
    async with target.connect() as conn:
        for table in tables:
            if await conn.scalar(select(func.count()).select_from(table)):
                sys.exit(f"The target already has rows in {table.name}. Copy into an empty, freshly migrated database.")

    data: dict[str, list[dict]] = {}
    problems: list[str] = []
    async with source.connect() as conn:
        for table in tables:
            rows = [dict(r._mapping) for r in await conn.execute(select(table))]
            for row in rows:
                for column in table.columns:
                    value = row.get(column.name)
                    # SQLite never enforced String(n) lengths; Postgres does.
                    if isinstance(column.type, String) and column.type.length and isinstance(value, str) and len(value) > column.type.length:
                        problems.append(f"{table.name}.{column.name} (id {row.get('id')}): {len(value)} characters, limit {column.type.length}")
                    # SQLite gives back naive datetimes; store them as the UTC they are.
                    if isinstance(column.type, DateTime) and column.type.timezone and isinstance(value, datetime):
                        row[column.name] = as_utc(value)
            data[table.name] = rows

    # SQLite only enforces foreign keys when asked, so older databases can hold links to rows
    # deleted since. Postgres refuses them. Where the schema says ON DELETE SET NULL, apply
    # now what the database should have done then; anything else is reported.
    repaired: list[str] = []
    for table in tables:
        for fk in table.foreign_keys:
            parents = {r[fk.column.name] for r in data[fk.column.table.name]}
            for row in data[table.name]:
                value = row.get(fk.parent.name)
                if value is None or value in parents:
                    continue
                if (fk.ondelete or "").upper() == "SET NULL":
                    row[fk.parent.name] = None
                    repaired.append(f"{table.name}.{fk.parent.name} (id {row.get('id')}) pointed to a deleted {fk.column.table.name} row; cleared")
                else:
                    problems.append(f"{table.name}.{fk.parent.name} (id {row.get('id')}) points to a missing {fk.column.table.name} row")
    if problems:
        sys.exit("Nothing copied. Fix these first:\n  " + "\n  ".join(problems))
    for line in repaired:
        print(f"Repaired: {line}")

    async with target.begin() as conn:
        for table in tables:
            rows = data[table.name]
            for start in range(0, len(rows), 500):
                await conn.execute(insert(table), rows[start : start + 500])
            print(f"{table.name}: {len(rows)} row(s)")
    print("Done. Point DATABASE_URL at the target and restart the backend.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("create-admin", help="Create an admin account")
    p.add_argument("--email", required=True)
    p.add_argument("--name", required=True)
    p = sub.add_parser("reset-password", help="Give an account a temporary password (also unlocks and reactivates it)")
    p.add_argument("--email", required=True)
    p = sub.add_parser("copy-db", help="Copy all data into another (empty, migrated) database")
    p.add_argument("--source", required=True)
    p.add_argument("--target", required=True)
    args = parser.parse_args(argv)
    if args.command == "create-admin":
        asyncio.run(create_admin(args.email, args.name))
    elif args.command == "reset-password":
        asyncio.run(reset_password(args.email))
    else:
        asyncio.run(copy_db(args.source, args.target))


if __name__ == "__main__":
    main()
