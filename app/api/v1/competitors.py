"""An organization's competitors, their sources, and testing a source before saving it."""

import uuid
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import case, func, select
from sqlalchemy.orm import selectinload

from app.api.deps import DbSession
from app.auth import activity
from app.auth.deps import OrgMember, ensure_org_access, require
from app.auth.permissions import Permission
from app.models import Competitor, IntelItem, Source, User
from app.schemas.competitor import (
    MAX_SOURCES_PER_COMPETITOR,
    CompetitorCreate,
    CompetitorRead,
    CompetitorStats,
    CompetitorUpdate,
    PreviewItem,
    SourceCreate,
    SourceRead,
    SourceTest,
    SourceTestResult,
    SourceUpdate,
)
from app.scraper import SourceError, read_source
from app.services.periods import as_utc, utcnow
from app.services.scanner import http_client

router = APIRouter(tags=["competitors"])
READ = [Depends(require(Permission.ORGS_READ))]
WRITE = [Depends(require(Permission.SOURCES_WRITE))]
Reader = Annotated[User, Depends(require(Permission.ORGS_READ))]
Writer = Annotated[User, Depends(require(Permission.SOURCES_WRITE))]


async def _stats(db: DbSession, org_id: uuid.UUID) -> dict[uuid.UUID, CompetitorStats]:
    now = utcnow()
    d30, d90 = now - timedelta(days=30), now - timedelta(days=90)
    # Archive items only count as recent when their date is real, not the day we first saw them.
    recent = (IntelItem.event_at >= d30) & (IntelItem.is_baseline.is_(False) | IntelItem.date_source.in_(["feed", "page"]))
    rows = (
        await db.execute(
            select(
                IntelItem.competitor_id,
                func.count(),
                func.sum(case((recent, 1), else_=0)),
                # Undated archive items carry the day we first saw them, which says nothing about activity.
                func.max(case((IntelItem.is_baseline.is_(False) | (IntelItem.date_source != "none"), IntelItem.event_at), else_=None)),
                func.max(case((IntelItem.event_at >= d90, IntelItem.threat), else_=None)),
            )
            .where(IntelItem.organization_id == org_id, IntelItem.competitor_id.is_not(None))
            .group_by(IntelItem.competitor_id)
        )
    ).all()
    return {
        cid: CompetitorStats(items_total=total, items_30d=n30 or 0, last_item_at=as_utc(last) if last else None, max_threat_90d=threat)
        for cid, total, n30, last, threat in rows
    }


def _read(c: Competitor, stats: dict[uuid.UUID, CompetitorStats]) -> CompetitorRead:
    out = CompetitorRead.model_validate(c)
    out.stats = stats.get(c.id, CompetitorStats())
    return out


async def _get(db: DbSession, competitor_id: uuid.UUID, user: User | None = None) -> Competitor:
    """The competitor, if `user` may access its organization (404 otherwise, like a missing one)."""
    c = await db.scalar(select(Competitor).options(selectinload(Competitor.sources)).where(Competitor.id == competitor_id))
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Competitor not found")
    if user is not None:
        await ensure_org_access(db, user, c.organization_id)
    return c


async def _source(db: DbSession, source_id: uuid.UUID, user: User) -> Source:
    source = await db.get(Source, source_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Source not found")
    await _get(db, source.competitor_id, user)
    return source


@router.get("/orgs/{org_id}/competitors", response_model=list[CompetitorRead], dependencies=READ)
async def list_competitors(org_id: uuid.UUID, access: OrgMember, db: DbSession) -> list[CompetitorRead]:
    stmt = select(Competitor).options(selectinload(Competitor.sources)).where(Competitor.organization_id == org_id)
    rows = (await db.scalars(stmt.order_by(Competitor.priority, Competitor.name))).all()
    stats = await _stats(db, org_id)
    return [_read(c, stats) for c in rows]


@router.get("/competitors/{competitor_id}", response_model=CompetitorRead)
async def get_competitor(competitor_id: uuid.UUID, user: Reader, db: DbSession) -> CompetitorRead:
    c = await _get(db, competitor_id, user)
    return _read(c, await _stats(db, c.organization_id))


async def _name_taken(db: DbSession, org_id: uuid.UUID, name: str, exclude: uuid.UUID | None = None) -> bool:
    stmt = select(Competitor.id).where(Competitor.organization_id == org_id, func.lower(Competitor.name) == name.strip().lower())
    if exclude:
        stmt = stmt.where(Competitor.id != exclude)
    return await db.scalar(stmt) is not None


@router.post("/orgs/{org_id}/competitors", response_model=CompetitorRead, status_code=status.HTTP_201_CREATED, dependencies=WRITE)
async def create_competitor(org_id: uuid.UUID, payload: CompetitorCreate, request: Request, access: OrgMember, db: DbSession) -> CompetitorRead:
    if await _name_taken(db, org_id, payload.name):
        raise HTTPException(status.HTTP_409_CONFLICT, f"A competitor called '{payload.name}' already exists")
    c = Competitor(organization_id=org_id, **payload.model_dump(exclude={"sources"}))
    c.name = c.name.strip()
    c.sources = [Source(**s.model_dump()) for s in payload.sources]
    db.add(c)
    await db.flush()
    activity.record(
        db, "competitor.created", f"{access.user.email} added the competitor {c.name} to {access.org.name}", actor=access.user, request=request,
        target_type="competitor", target_id=c.id, details={"sources": len(payload.sources)},
    )
    await db.commit()
    return _read(await _get(db, c.id), {})


@router.patch("/competitors/{competitor_id}", response_model=CompetitorRead)
async def update_competitor(competitor_id: uuid.UUID, payload: CompetitorUpdate, request: Request, user: Writer, db: DbSession) -> CompetitorRead:
    c = await _get(db, competitor_id, user)
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and (changes["name"] is None or await _name_taken(db, c.organization_id, changes["name"], competitor_id)):
        raise HTTPException(status.HTTP_409_CONFLICT, "That name is empty or already used")
    for field, value in changes.items():
        if value is None and field in ("segment", "priority", "is_active"):
            continue
        setattr(c, field, value)
    activity.record(
        db, "competitor.updated", f"{user.email} updated the competitor {c.name}", actor=user, request=request,
        target_type="competitor", target_id=c.id, details={"fields": sorted(changes)},
    )
    await db.commit()
    return _read(await _get(db, competitor_id), await _stats(db, c.organization_id))


@router.delete("/competitors/{competitor_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_competitor(competitor_id: uuid.UUID, request: Request, user: Writer, db: DbSession) -> None:
    """Deletes the competitor, its sources and every item captured for it. Finished briefs keep their text."""
    c = await _get(db, competitor_id, user)
    activity.record(db, "competitor.deleted", f"{user.email} deleted the competitor {c.name}", actor=user, request=request, target_type="competitor", target_id=c.id)
    await db.delete(c)
    await db.commit()


@router.post("/competitors/{competitor_id}/sources", response_model=SourceRead, status_code=status.HTTP_201_CREATED)
async def add_source(competitor_id: uuid.UUID, payload: SourceCreate, request: Request, user: Writer, db: DbSession) -> Source:
    c = await _get(db, competitor_id, user)
    if len(c.sources) >= MAX_SOURCES_PER_COMPETITOR:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"A competitor can have at most {MAX_SOURCES_PER_COMPETITOR} sources.")
    source = Source(competitor_id=competitor_id, **payload.model_dump())
    db.add(source)
    await db.flush()
    activity.record(
        db, "source.created", f"{user.email} added the source {source.url} to {c.name}", actor=user, request=request,
        target_type="source", target_id=source.id,
    )
    await db.commit()
    return source


@router.patch("/sources/{source_id}", response_model=SourceRead)
async def update_source(source_id: uuid.UUID, payload: SourceUpdate, request: Request, user: Writer, db: DbSession) -> Source:
    source = await _source(db, source_id, user)
    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        if value is None and field != "include_pattern":
            continue
        setattr(source, field, value)
    if {"url", "kind", "include_pattern"} & changes.keys():
        source.last_status, source.last_error, source.resolved = "never", None, None
    activity.record(
        db, "source.updated", f"{user.email} updated the source {source.url}", actor=user, request=request,
        target_type="source", target_id=source.id, details={"fields": sorted(changes)},
    )
    await db.commit()
    return source


@router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_source(source_id: uuid.UUID, request: Request, user: Writer, db: DbSession) -> None:
    """Items already captured from the source are kept."""
    source = await _source(db, source_id, user)
    activity.record(db, "source.deleted", f"{user.email} deleted the source {source.url}", actor=user, request=request, target_type="source", target_id=source.id)
    await db.delete(source)
    await db.commit()


@router.post("/sources/test", response_model=SourceTestResult, dependencies=WRITE)
async def test_source(payload: SourceTest) -> SourceTestResult:
    """Read a source without saving anything, to check the URL and pattern before adding it."""
    async with http_client() as client:
        try:
            result = await read_source(client, payload.kind, payload.url, payload.include_pattern)
        except SourceError as exc:
            return SourceTestResult(ok=False, error=str(exc))
    items = sorted(result.items, key=lambda i: (i.published_at is not None, i.published_at), reverse=True)
    return SourceTestResult(
        ok=bool(items),
        kind=result.kind,
        resolved_url=result.url,
        count=len(items),
        dated=sum(1 for i in items if i.published_at),
        items=[PreviewItem(url=i.url, title=i.title, published_at=i.published_at, date_source=i.date_source, snippet=i.snippet) for i in items[:15]],
        error=None if items else "The source was read but listed no items. Check the URL or the pattern.",
    )
