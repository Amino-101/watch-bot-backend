"""Accounts, roles and the activity log. Admin only.

Accounts are deactivated, never deleted, so the activity log and "run by" records keep their
meaning. WatchBot always keeps at least one active admin.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select

from app.api.deps import DbSession
from app.auth import activity
from app.auth.deps import require
from app.auth.passwords import hash_password_async, password_problem, temporary_password
from app.auth.permissions import ROLE_INFO, ROLE_PERMISSIONS, Permission, Role, role_label
from app.auth.sessions import revoke_user_sessions
from app.core.time import utcnow
from app.models import ActivityEvent, User
from app.schemas.auth import ActivityPage, ActivityRead, PasswordReset, RoleRead, UserCreate, UserCreated, UserRead, UserUpdate

router = APIRouter(tags=["users"])
Admin = Annotated[User, Depends(require(Permission.USERS_MANAGE))]


async def _get(db: DbSession, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return user


async def _other_active_admins(db: DbSession, user: User) -> int:
    stmt = select(func.count()).select_from(User).where(User.role == Role.ADMIN, User.is_active.is_(True), User.id != user.id)
    return await db.scalar(stmt) or 0


@router.get("/roles", response_model=list[RoleRead], dependencies=[Depends(require(Permission.USERS_MANAGE))])
async def list_roles() -> list[RoleRead]:
    return [
        RoleRead(id=role, label=label, description=description, permissions=sorted(ROLE_PERMISSIONS[role]))
        for role, (label, description) in ROLE_INFO.items()
    ]


@router.get("/users", response_model=list[UserRead], dependencies=[Depends(require(Permission.USERS_MANAGE))])
async def list_users(db: DbSession) -> list[User]:
    return list((await db.scalars(select(User).order_by(User.is_active.desc(), User.full_name))).all())


@router.post("/users", response_model=UserCreated, status_code=status.HTTP_201_CREATED)
async def create_user(payload: UserCreate, request: Request, admin: Admin, db: DbSession) -> UserCreated:
    if await db.scalar(select(User.id).where(User.email == payload.email)):
        raise HTTPException(status.HTTP_409_CONFLICT, "An account with this email already exists.")
    password = payload.password or temporary_password()
    if problem := password_problem(password, email=payload.email):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, problem)
    user = User(
        email=payload.email,
        full_name=payload.full_name,
        role=payload.role,
        password_hash=await hash_password_async(password),
        # Whoever set it, an admin-chosen password is temporary.
        must_change_password=True,
        password_changed_at=utcnow(),
    )
    db.add(user)
    await db.flush()
    activity.record(
        db, "user.created", f"{admin.email} added {user.email} as {role_label(payload.role)}",
        actor=admin, request=request, target_type="user", target_id=user.id, details={"role": payload.role},
    )
    await db.commit()
    await db.refresh(user)
    return UserCreated(user=UserRead.model_validate(user), temporary_password=password)


@router.patch("/users/{user_id}", response_model=UserRead)
async def update_user(user_id: uuid.UUID, payload: UserUpdate, request: Request, admin: Admin, db: DbSession) -> User:
    user = await _get(db, user_id)
    changes = payload.model_dump(exclude_unset=True, exclude_none=True)
    demoting = "role" in changes and changes["role"] != user.role
    deactivating = changes.get("is_active") is False and user.is_active
    if user.id == admin.id and (demoting or deactivating):
        raise HTTPException(status.HTTP_409_CONFLICT, "You can't change your own role or deactivate yourself. Ask another admin.")
    if user.role == Role.ADMIN and user.is_active and (demoting or deactivating) and not await _other_active_admins(db, user):
        raise HTTPException(status.HTTP_409_CONFLICT, "WatchBot needs at least one active admin.")

    if "full_name" in changes and changes["full_name"] != user.full_name:
        user.full_name = changes["full_name"]
    if demoting:
        before = user.role
        user.role = changes["role"]
        activity.record(
            db, "user.role_changed", f"{admin.email} changed {user.email} from {role_label(before)} to {role_label(user.role)}",
            actor=admin, request=request, target_type="user", target_id=user.id, details={"from": before, "to": user.role},
        )
    if "is_active" in changes and changes["is_active"] != user.is_active:
        user.is_active = changes["is_active"]
        if not user.is_active:
            await revoke_user_sessions(db, user.id)
        activity.record(
            db, "user.activated" if user.is_active else "user.deactivated",
            f"{admin.email} {'reactivated' if user.is_active else 'deactivated'} {user.email}",
            actor=admin, request=request, target_type="user", target_id=user.id,
        )
    await db.commit()
    await db.refresh(user)
    return user


@router.post("/users/{user_id}/reset-password", response_model=PasswordReset)
async def reset_password(user_id: uuid.UUID, request: Request, admin: Admin, db: DbSession) -> PasswordReset:
    """Issues a new temporary password, unlocks the account and signs it out everywhere."""
    user = await _get(db, user_id)
    if user.id == admin.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "Use “Change password” for your own account.")
    password = temporary_password()
    user.password_hash = await hash_password_async(password)
    user.must_change_password = True
    user.password_changed_at = utcnow()
    user.failed_logins = 0
    user.locked_until = None
    await revoke_user_sessions(db, user.id)
    activity.record(db, "user.password_reset", f"{admin.email} reset the password of {user.email}", actor=admin, request=request, target_type="user", target_id=user.id)
    await db.commit()
    return PasswordReset(temporary_password=password)


@router.post("/users/{user_id}/unlock", response_model=UserRead)
async def unlock_user(user_id: uuid.UUID, request: Request, admin: Admin, db: DbSession) -> User:
    user = await _get(db, user_id)
    user.failed_logins = 0
    user.locked_until = None
    activity.record(db, "user.unlocked", f"{admin.email} unlocked {user.email}", actor=admin, request=request, target_type="user", target_id=user.id)
    await db.commit()
    await db.refresh(user)
    return user


@router.get("/activity", response_model=ActivityPage, dependencies=[Depends(require(Permission.ACTIVITY_READ))])
async def list_activity(
    db: DbSession,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    action: str | None = Query(None, max_length=64, description="Prefix, e.g. 'auth.' or 'connection.'"),
    q: str | None = Query(None, max_length=200, description="Text in the summary or actor email"),
) -> ActivityPage:
    stmt = select(ActivityEvent)
    if action:
        stmt = stmt.where(ActivityEvent.action.startswith(action))
    if q:
        needle = f"%{q.strip().lower()}%"
        stmt = stmt.where(func.lower(ActivityEvent.summary).like(needle) | func.lower(ActivityEvent.actor_email).like(needle))
    total = await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = await db.scalars(stmt.order_by(ActivityEvent.created_at.desc(), ActivityEvent.id).limit(limit).offset(offset))
    return ActivityPage(items=[ActivityRead.model_validate(r) for r in rows], total=total)
