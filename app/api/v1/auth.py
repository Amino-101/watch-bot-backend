"""Signing in and out, first-run setup, and the signed-in user's own account.

`public_router` is reachable without a session (CSRF-checked); `router` sits behind sign-in
like every other /api/v1 route.
"""

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import DbSession
from app.auth import activity
from app.auth.deps import CurrentSession, CurrentUser, csrf_protect
from app.auth.passwords import hash_password_async, password_problem, verify_password_async
from app.auth.permissions import Role, permissions_for
from app.auth.sessions import clear_cookie, revoke_session, revoke_user_sessions, start_session
from app.core.config import get_settings
from app.core.time import as_utc, utcnow
from app.models import Membership, Organization, User
from app.schemas.auth import ChangePasswordRequest, LoginRequest, MeRead, SetupRequest, SetupStatus, UserRead

public_router = APIRouter(prefix="/auth", tags=["auth"], dependencies=[Depends(csrf_protect)])
router = APIRouter(prefix="/auth", tags=["auth"])

# One message for every failure, so the response never reveals whether an email has an account.
_LOGIN_FAILED = "Email or password is incorrect. After {n} wrong attempts the account is locked for {m} minutes."


def me(user: User) -> MeRead:
    base = UserRead.model_validate(user)
    return MeRead(**base.model_dump(), locked_until=user.locked_until, permissions=sorted(permissions_for(user.role)))


async def _user_count(db: DbSession) -> int:
    return await db.scalar(select(func.count()).select_from(User)) or 0


@public_router.get("/setup-status", response_model=SetupStatus)
async def setup_status(db: DbSession) -> SetupStatus:
    """True until the first account exists; the app then shows "create the first admin"."""
    return SetupStatus(needs_setup=await _user_count(db) == 0)


@public_router.post("/setup", response_model=MeRead, status_code=status.HTTP_201_CREATED)
async def setup(payload: SetupRequest, request: Request, response: Response, db: DbSession) -> MeRead:
    """Creates the first admin and signs them in. Refused once any account exists."""
    if await _user_count(db):
        raise HTTPException(status.HTTP_409_CONFLICT, "WatchBot is already set up. Sign in instead.")
    if problem := password_problem(payload.password, email=payload.email):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, problem)
    now = utcnow()
    user = User(
        email=payload.email,
        full_name=payload.full_name,
        role=Role.ADMIN,
        password_hash=await hash_password_async(payload.password),
        password_changed_at=now,
        last_login_at=now,
    )
    db.add(user)
    try:
        await db.flush()
        # Two first-run requests at once must not both create an admin.
        if await _user_count(db) > 1:
            raise IntegrityError("setup race", None, Exception())
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "WatchBot is already set up. Sign in instead.")
    # Organizations that exist before the first account (the bundled starter) become theirs.
    for org_id in (await db.scalars(select(Organization.id))).all():
        db.add(Membership(organization_id=org_id, user_id=user.id, role="owner"))
    await start_session(db, user, request, response)
    activity.record(db, "auth.setup", f"{user.email} created the first admin account", actor=user, request=request, target_type="user", target_id=user.id)
    await db.commit()
    return me(user)


@public_router.post("/login", response_model=MeRead)
async def login(payload: LoginRequest, request: Request, response: Response, db: DbSession) -> MeRead:
    settings = get_settings()
    user = await db.scalar(select(User).where(User.email == payload.email))
    now = utcnow()
    locked = user is not None and (as_utc(user.locked_until) or now) > now
    usable = user is not None and user.auth_provider == "local" and user.is_active and not locked
    # Always run the hash check, even for unknown emails, so timing reveals nothing.
    ok, needs_rehash = await verify_password_async(payload.password, user.password_hash if usable and user else None)
    if not (usable and ok):
        if user is not None and usable:
            user.failed_logins += 1
            if user.failed_logins >= settings.login_max_failures:
                user.locked_until = now + timedelta(minutes=settings.login_lockout_minutes)
                user.failed_logins = 0
                activity.record(db, "auth.locked", f"{user.email} locked after {settings.login_max_failures} wrong passwords", actor=user, request=request, target_type="user", target_id=user.id)
        reason = "unknown email" if user is None else "locked" if locked else "inactive" if not user.is_active else "wrong password"
        activity.record(db, "auth.login_failed", f"Failed sign-in for {payload.email} ({reason})", actor_email=payload.email, request=request)
        await db.commit()
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            _LOGIN_FAILED.format(n=settings.login_max_failures, m=settings.login_lockout_minutes),
        )
    if user is None:  # unreachable: `usable` implies a user
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in failed.")
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = now
    if needs_rehash:
        user.password_hash = await hash_password_async(payload.password)
    await start_session(db, user, request, response)
    activity.record(db, "auth.login", f"{user.email} signed in", actor=user, request=request, target_type="user", target_id=user.id)
    await db.commit()
    return me(user)


@public_router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request, response: Response, db: DbSession) -> None:
    """Ends this browser's session. Safe to call when already signed out."""
    token = request.cookies.get(get_settings().session_cookie_name)
    await revoke_session(db, token)
    await db.commit()
    clear_cookie(response)


@router.get("/me", response_model=MeRead)
async def read_me(user: CurrentUser) -> MeRead:
    return me(user)


@router.post("/change-password", response_model=MeRead)
async def change_password(
    payload: ChangePasswordRequest, request: Request, user: CurrentUser, session: CurrentSession, db: DbSession
) -> MeRead:
    ok, _ = await verify_password_async(payload.current_password, user.password_hash)
    if not ok:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Your current password is incorrect.")
    if payload.new_password == payload.current_password:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Choose a password different from the current one.")
    if problem := password_problem(payload.new_password, email=user.email):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, problem)
    user.password_hash = await hash_password_async(payload.new_password)
    user.must_change_password = False
    user.password_changed_at = utcnow()
    # Any other browser signed in with the old password is signed out.
    await revoke_user_sessions(db, user.id, keep=session)
    activity.record(db, "auth.password_changed", f"{user.email} changed their password", actor=user, request=request, target_type="user", target_id=user.id)
    await db.commit()
    return me(user)
