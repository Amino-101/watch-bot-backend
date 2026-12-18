"""Writes to the activity log. Callers add the event to their own transaction, so the record and
the change it describes are committed (or rolled back) together."""

from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.sessions import client_ip
from app.models import ActivityEvent, User


def record(
    db: AsyncSession,
    action: str,
    summary: str,
    *,
    actor: User | None = None,
    actor_email: str | None = None,
    request: Request | None = None,
    target_type: str | None = None,
    target_id: object | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    db.add(
        ActivityEvent(
            actor_id=actor.id if actor else None,
            actor_email=actor.email if actor else actor_email,
            action=action,
            summary=summary[:500],
            target_type=target_type,
            target_id=str(target_id) if target_id is not None else None,
            details=details or None,
            ip=client_ip(request) if request else None,
        )
    )
