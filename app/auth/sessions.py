"""Server-side sign-in sessions.

The browser holds a random token in an httpOnly cookie; the database holds its SHA-256. Every
request re-reads the user, so deactivating someone or changing their role applies immediately,
and signing out (or an admin reset) revokes the session for good, which a stateless JWT can't do.
"""

import hashlib
import secrets
from datetime import timedelta

from fastapi import Request, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time import as_utc, utcnow
from app.models import User, UserSession

# Don't write last_seen_at on every request; once a minute is plenty for the idle timeout.
_TOUCH_EVERY = timedelta(minutes=1)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def start_session(db: AsyncSession, user: User, request: Request, response: Response) -> None:
    settings = get_settings()
    token = secrets.token_urlsafe(32)
    now = utcnow()
    db.add(
        UserSession(
            user_id=user.id,
            token_hash=_hash(token),
            created_at=now,
            last_seen_at=now,
            expires_at=now + timedelta(hours=settings.session_absolute_hours),
            ip=client_ip(request),
            user_agent=(request.headers.get("user-agent") or "")[:300] or None,
        )
    )
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=settings.session_absolute_hours * 3600,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


def clear_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(settings.session_cookie_name, path="/", httponly=True, secure=settings.cookie_secure, samesite="lax")


async def resolve_session(db: AsyncSession, token: str | None) -> tuple[User, UserSession] | None:
    """The active user behind a cookie token, or None if it is unknown, expired, revoked or disabled."""
    if not token:
        return None
    row = (
        await db.execute(
            select(UserSession, User).join(User, User.id == UserSession.user_id).where(UserSession.token_hash == _hash(token))
        )
    ).first()
    if row is None:
        return None
    session, user = row
    now = utcnow()
    idle_limit = timedelta(minutes=get_settings().session_idle_minutes)
    if (
        session.revoked_at is not None
        or as_utc(session.expires_at) <= now
        or as_utc(session.last_seen_at) + idle_limit <= now
        or not user.is_active
    ):
        return None
    if now - as_utc(session.last_seen_at) >= _TOUCH_EVERY:
        session.last_seen_at = now
        await db.commit()
    return user, session


async def revoke_session(db: AsyncSession, token: str | None) -> None:
    if token:
        await db.execute(update(UserSession).where(UserSession.token_hash == _hash(token)).values(revoked_at=utcnow()))


async def revoke_user_sessions(db: AsyncSession, user_id, *, keep: UserSession | None = None) -> None:
    """Signs a user out everywhere (optionally except the current browser)."""
    stmt = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
    if keep is not None:
        stmt = stmt.where(UserSession.id != keep.id)
    await db.execute(stmt.values(revoked_at=utcnow()))
