"""Request guards: CSRF, "who is signed in", "may they do this" and "may they see this organization".

Every /api/v1 route except sign-in runs `current_user` (it is attached to the router), so a new
endpoint is protected by default. Routes then declare what they need with `require(...)`, and
organization-scoped routes also go through `org_access` (or `ensure_org_access` for rows reached
by their own id). No access to an organization answers 404, not 403, so ids of other
organizations aren't confirmed to exist.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import Permission, Role, permissions_for
from app.auth.sessions import resolve_session
from app.core.config import get_settings
from app.core.database import get_db
from app.models import Membership, Organization, User, UserSession

CSRF_HEADER = "X-Requested-With"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# The only things a user who must change their password can do first.
_PASSWORD_CHANGE_ALLOWED = ("/api/v1/auth/me", "/api/v1/auth/change-password", "/api/v1/auth/logout")


def csrf_protect(request: Request) -> None:
    """Cookie auth needs CSRF protection on writes. Browsers won't add a custom header to a
    cross-site form post, and a cross-site fetch with one needs a CORS preflight we refuse.
    The Origin, when sent, must also be one of ours."""
    if request.method in SAFE_METHODS:
        return
    if not request.headers.get(CSRF_HEADER):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing request header; reload the page and try again.")
    origin = request.headers.get("origin")
    if origin and origin not in get_settings().cors_origins and urlparse(origin).netloc != request.headers.get("host"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Request from an unknown origin.")


async def _authenticate(request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> tuple[User, UserSession]:
    token = request.cookies.get(get_settings().session_cookie_name)
    found = await resolve_session(db, token)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in to continue.", headers={"WWW-Authenticate": "Session"})
    user, session = found
    if user.must_change_password and request.url.path not in _PASSWORD_CHANGE_ALLOWED:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Change your temporary password first.", headers={"X-Password-Change": "required"})
    request.state.user = user
    request.state.user_id = str(user.id)
    return user, session


async def current_user(auth: Annotated[tuple[User, UserSession], Depends(_authenticate)], _: None = Depends(csrf_protect)) -> User:
    return auth[0]


async def current_session(auth: Annotated[tuple[User, UserSession], Depends(_authenticate)]) -> UserSession:
    return auth[1]


CurrentUser = Annotated[User, Depends(current_user)]
CurrentSession = Annotated[UserSession, Depends(current_session)]


def require(*needed: Permission) -> Callable[..., Awaitable[User]]:
    """Dependency that lets the request through only if the user's role grants every permission."""

    async def check(user: CurrentUser) -> User:
        granted = permissions_for(user.role)
        if not all(p in granted for p in needed):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Your role doesn't allow this.")
        return user

    # Read by the tests that check every route declares what it needs.
    check.permissions = needed  # type: ignore[attr-defined]
    return check


# ---------------------------------------------------------------- organizations


@dataclass
class OrgAccess:
    org: Organization
    user: User
    # owner | member | admin (an admin who isn't a member)
    role: str

    @property
    def can_manage(self) -> bool:
        """Change members, delete the organization."""
        return self.role in ("owner", "admin")


async def org_role(db: AsyncSession, user: User, organization_id: uuid.UUID) -> str | None:
    """owner | member | admin | None (no access)."""
    role = await db.scalar(select(Membership.role).where(Membership.organization_id == organization_id, Membership.user_id == user.id))
    if role:
        return role
    return "admin" if user.role == Role.ADMIN else None


async def ensure_org_access(db: AsyncSession, user: User, organization_id: uuid.UUID) -> OrgAccess:
    org = await db.get(Organization, organization_id)
    role = await org_role(db, user, organization_id) if org else None
    if org is None or role is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Organization not found")
    return OrgAccess(org, user, role)


async def org_access(org_id: uuid.UUID, db: Annotated[AsyncSession, Depends(get_db)], user: CurrentUser) -> OrgAccess:
    return await ensure_org_access(db, user, org_id)


OrgMember = Annotated[OrgAccess, Depends(org_access)]


async def org_manager(access: OrgMember) -> OrgAccess:
    if not access.can_manage:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an owner of this organization can do this.")
    return access


OrgManager = Annotated[OrgAccess, Depends(org_manager)]
