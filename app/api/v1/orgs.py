"""Organizations: the company we analyse the market for, who works on it, and import/export of its watch list.

Reading needs `orgs:read` and membership (admins see every organization); changing needs
`orgs:write`; members and deletion are for the organization's owners (and admins).
"""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.api.deps import DbSession
from app.auth import activity
from app.auth.deps import OrgManager, OrgMember, require
from app.auth.permissions import Permission, Role
from app.core.time import utcnow
from app.models import AnalysisRun, Competitor, Membership, Organization, Source, User
from app.schemas.auth import normalize_email
from app.schemas.competitor import ImportPayload, ImportResult
from app.schemas.organization import MemberAdd, MemberRead, MemberUpdate, OrganizationCreate, OrganizationRead, OrganizationUpdate
from app.services.watchlist import ai_prompt, apply_import, import_schema, load_starter

router = APIRouter(tags=["organizations"])
READ = [Depends(require(Permission.ORGS_READ))]
WRITE = [Depends(require(Permission.ORGS_WRITE))]


async def _read(db: DbSession, user: User, orgs: list[Organization]) -> list[OrganizationRead]:
    ids = [o.id for o in orgs]

    async def counts(stmt) -> dict:
        return {k: v for k, v in (await db.execute(stmt)).all()}

    comps = await counts(select(Competitor.organization_id, func.count()).where(Competitor.organization_id.in_(ids)).group_by(Competitor.organization_id))
    srcs = await counts(
        select(Competitor.organization_id, func.count()).join(Source).where(Competitor.organization_id.in_(ids)).group_by(Competitor.organization_id)
    )
    runs = await counts(select(AnalysisRun.organization_id, func.count()).where(AnalysisRun.organization_id.in_(ids)).group_by(AnalysisRun.organization_id))
    roles = await counts(select(Membership.organization_id, Membership.role).where(Membership.user_id == user.id, Membership.organization_id.in_(ids)))
    out = []
    for o in orgs:
        r = OrganizationRead.model_validate(o)
        r.competitors_count, r.sources_count, r.runs_count = comps.get(o.id, 0), srcs.get(o.id, 0), runs.get(o.id, 0)
        r.my_role = roles.get(o.id)
        out.append(r)
    return out


@router.get("/orgs", response_model=list[OrganizationRead])
async def list_orgs(user: User = Depends(require(Permission.ORGS_READ)), db: DbSession = None) -> list[OrganizationRead]:  # type: ignore[assignment]
    """The organizations the user belongs to; admins see all of them."""
    stmt = select(Organization).order_by(Organization.name)
    if user.role != Role.ADMIN:
        stmt = stmt.join(Membership, Membership.organization_id == Organization.id).where(Membership.user_id == user.id)
    return await _read(db, user, list((await db.scalars(stmt)).all()))


@router.get("/orgs/{org_id}", response_model=OrganizationRead, dependencies=READ)
async def get_org(access: OrgMember, db: DbSession) -> OrganizationRead:
    return (await _read(db, access.user, [access.org]))[0]


@router.post("/orgs", response_model=OrganizationRead, status_code=status.HTTP_201_CREATED)
async def create_org(payload: OrganizationCreate, request: Request, db: DbSession, user: User = Depends(require(Permission.ORGS_WRITE))) -> OrganizationRead:
    """The creator becomes its owner."""
    org = Organization(**payload.model_dump())
    org.name = org.name.strip()
    db.add(org)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "An organization with this name already exists")
    db.add(Membership(organization_id=org.id, user_id=user.id, role="owner"))
    activity.record(db, "org.created", f"{user.email} created the organization {org.name}", actor=user, request=request, target_type="organization", target_id=org.id)
    await db.commit()
    await db.refresh(org)
    return (await _read(db, user, [org]))[0]


@router.patch("/orgs/{org_id}", response_model=OrganizationRead, dependencies=WRITE)
async def update_org(payload: OrganizationUpdate, request: Request, access: OrgMember, db: DbSession) -> OrganizationRead:
    org = access.org
    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        # These columns are non-nullable; an explicit null means "leave as is".
        if value is None and field != "website":
            continue
        setattr(org, field, value)
    org.updated_at = utcnow()
    activity.record(
        db, "org.updated", f"{access.user.email} updated the profile of {org.name}", actor=access.user, request=request,
        target_type="organization", target_id=org.id, details={"fields": sorted(changes)},
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "An organization with this name already exists")
    await db.refresh(org)
    return (await _read(db, access.user, [org]))[0]


@router.delete("/orgs/{org_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=WRITE)
async def delete_org(request: Request, access: OrgManager, db: DbSession) -> None:
    """Deletes the organization with its competitors, sources, captured items and briefs."""
    activity.record(db, "org.deleted", f"{access.user.email} deleted the organization {access.org.name}", actor=access.user, request=request, target_type="organization", target_id=access.org.id)
    await db.delete(access.org)
    await db.commit()


# ---------------------------------------------------------------- members


async def _members(db: DbSession, org_id: uuid.UUID) -> list[MemberRead]:
    stmt = select(Membership, User).join(User, User.id == Membership.user_id).where(Membership.organization_id == org_id).order_by(User.full_name)
    return [
        MemberRead(user_id=u.id, email=u.email, full_name=u.full_name, user_role=u.role, role=m.role, created_at=m.created_at)
        for m, u in (await db.execute(stmt)).all()
    ]


async def _owners_left(db: DbSession, org_id: uuid.UUID, without: uuid.UUID) -> int:
    stmt = select(func.count()).select_from(Membership).where(Membership.organization_id == org_id, Membership.role == "owner", Membership.user_id != without)
    return await db.scalar(stmt) or 0


@router.get("/orgs/{org_id}/members", response_model=list[MemberRead], dependencies=READ)
async def list_members(access: OrgMember, db: DbSession) -> list[MemberRead]:
    return await _members(db, access.org.id)


@router.post("/orgs/{org_id}/members", response_model=list[MemberRead], status_code=status.HTTP_201_CREATED, dependencies=WRITE)
async def add_member(payload: MemberAdd, request: Request, access: OrgManager, db: DbSession) -> list[MemberRead]:
    """Adds an existing account by email (admins create accounts on the Users page)."""
    try:
        email = normalize_email(payload.email)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))
    user = await db.scalar(select(User).where(User.email == email))
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No account with this email. An admin can add it on the Users page.")
    if await db.get(Membership, (access.org.id, user.id)):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{user.full_name} is already a member.")
    db.add(Membership(organization_id=access.org.id, user_id=user.id, role=payload.role))
    activity.record(
        db, "member.added", f"{access.user.email} added {user.email} to {access.org.name} as {payload.role}", actor=access.user, request=request,
        target_type="organization", target_id=access.org.id, details={"user": user.email, "role": payload.role},
    )
    await db.commit()
    return await _members(db, access.org.id)


async def _membership(db: DbSession, org_id: uuid.UUID, user_id: uuid.UUID) -> tuple[Membership, User]:
    m = await db.get(Membership, (org_id, user_id))
    user = await db.get(User, user_id)
    if m is None or user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not a member of this organization")
    return m, user


@router.patch("/orgs/{org_id}/members/{user_id}", response_model=list[MemberRead], dependencies=WRITE)
async def update_member(user_id: uuid.UUID, payload: MemberUpdate, request: Request, access: OrgManager, db: DbSession) -> list[MemberRead]:
    m, user = await _membership(db, access.org.id, user_id)
    if m.role == "owner" and payload.role != "owner" and not await _owners_left(db, access.org.id, user_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "An organization needs at least one owner.")
    if m.role != payload.role:
        activity.record(
            db, "member.role_changed", f"{access.user.email} made {user.email} {payload.role} of {access.org.name}", actor=access.user, request=request,
            target_type="organization", target_id=access.org.id, details={"user": user.email, "from": m.role, "to": payload.role},
        )
        m.role = payload.role
    await db.commit()
    return await _members(db, access.org.id)


@router.delete("/orgs/{org_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=WRITE)
async def remove_member(user_id: uuid.UUID, request: Request, access: OrgManager, db: DbSession) -> None:
    m, user = await _membership(db, access.org.id, user_id)
    if m.role == "owner" and not await _owners_left(db, access.org.id, user_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "An organization needs at least one owner.")
    activity.record(
        db, "member.removed", f"{access.user.email} removed {user.email} from {access.org.name}", actor=access.user, request=request,
        target_type="organization", target_id=access.org.id, details={"user": user.email},
    )
    await db.delete(m)
    await db.commit()


# ---------------------------------------------------------------- import / export


@router.post("/orgs/{org_id}/import", response_model=ImportResult, dependencies=[Depends(require(Permission.SOURCES_WRITE))])
async def import_watchlist(payload: ImportPayload, request: Request, access: OrgMember, db: DbSession) -> ImportResult:
    """Add or update competitors (by name) and their sources (by URL), optionally the profile. All or nothing."""
    if not payload.dry_run:
        # Recorded in the same transaction, so it is rolled back with the import if that fails.
        activity.record(
            db, "org.imported", f"{access.user.email} imported a watch list into {access.org.name}", actor=access.user, request=request,
            target_type="organization", target_id=access.org.id, details={"competitors": len(payload.competitors), "profile": payload.organization is not None},
        )
    return await apply_import(db, access.org, payload)


@router.get("/import/schema", dependencies=READ)
async def watchlist_schema() -> dict:
    """The JSON schema of an import file (profile and competitors with their sources)."""
    return import_schema()


@router.get("/orgs/{org_id}/import/prompt", dependencies=[Depends(require(Permission.SOURCES_WRITE))])
async def watchlist_prompt(access: OrgMember, db: DbSession, part: Literal["competitors", "profile", "all"] = "competitors") -> dict:
    """A ready-made prompt for an AI assistant: it answers with JSON that pastes straight back into the import."""
    names = (await db.scalars(select(Competitor.name).where(Competitor.organization_id == access.org.id).order_by(Competitor.name))).all()
    return {"prompt": ai_prompt(access.org, list(names), part), "schema": import_schema()}


@router.get("/orgs/{org_id}/export", dependencies=READ)
async def export_watchlist(access: OrgMember, db: DbSession) -> dict:
    """The profile and watch list in the import format, for backup or for a colleague's WatchBot."""
    org = access.org
    stmt = select(Competitor).options(selectinload(Competitor.sources)).where(Competitor.organization_id == org.id).order_by(Competitor.priority, Competitor.name)
    competitors = (await db.scalars(stmt)).all()
    return {
        "organization": OrganizationCreate.model_validate(org, from_attributes=True).model_dump(),
        "competitors": [
            {
                "name": c.name,
                "segment": c.segment,
                "website": c.website,
                "description": c.description,
                "watch_notes": c.watch_notes,
                "priority": c.priority,
                "sources": [{"label": s.label, "url": s.url, "kind": s.kind, "include_pattern": s.include_pattern} for s in c.sources],
            }
            for c in competitors
        ],
    }


@router.get("/import/starter", dependencies=WRITE)
async def starter_watchlist() -> dict:
    """The demo starter shipped in examples/."""
    if (starter := load_starter()) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "examples/starter.json is missing")
    return starter
