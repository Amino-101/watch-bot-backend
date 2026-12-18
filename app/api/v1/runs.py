"""Competitive analysis runs and the briefs they produce."""

import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, PlainTextResponse
from sqlalchemy import inspect, select
from sqlalchemy.orm import defer

from app.analyst import AnalystError, ensure_analyst_configured
from app.api.deps import AnalystSettings, DbSession, SessionMaker
from app.auth import activity
from app.auth.deps import OrgMember, ensure_org_access, require
from app.auth.permissions import Permission
from app.core.config import get_settings
from app.models import AnalysisRun, Competitor, JobStatus, Organization, User
from app.schemas.run import PeriodOption, RunCreate, RunRead, RunSummary
from app.services.analysis import RunBusyError, RunPlanError, RunRequest, plan_run, request_from_run
from app.services.brief_export import html_export, markdown_export
from app.services.periods import PRESET_CADENCE, recent, utcnow
from app.services.schedule import can_search
from app.services.worker import cancel, start_now

router = APIRouter(tags=["runs"])
READ = [Depends(require(Permission.RESULTS_READ))]
START = [Depends(require(Permission.RUNS_START))]
Reader = Annotated[User, Depends(require(Permission.RESULTS_READ))]
Starter = Annotated[User, Depends(require(Permission.RUNS_START))]


# The exported brief is a page on the API's origin: it may only run its own inline script and
# load its font, so nothing in it (scraped text is escaped anyway) can reach the session.
_BRIEF_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def _summary(run: AnalysisRun, cls: type[RunSummary] = RunSummary) -> RunSummary:
    out = cls.model_validate(run)
    stats = run.stats or {}
    if "content" in inspect(run).unloaded:  # list views: the figures come from stats
        out.counts, out.cards = stats.get("counts") or {}, int(stats.get("cards") or 0)
    else:
        content = run.content or {}
        out.counts = content.get("counts") or {}
        out.cards = len(content.get("cards") or [])
    return out


async def _get(db: DbSession, run_id: uuid.UUID, user: User) -> AnalysisRun:
    run = await db.get(AnalysisRun, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Analysis not found")
    await ensure_org_access(db, user, run.organization_id)
    return run


async def _queue(
    org: Organization, req: RunRequest, user: User, request: Request, db: DbSession, sessionmaker: SessionMaker, background: BackgroundTasks,
    settings: AnalystSettings, rerun_of: uuid.UUID | None = None,
) -> RunSummary:
    try:
        ensure_analyst_configured(settings)
    except AnalystError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    try:
        run = await plan_run(db, org, req, requested_by=user.id)
    except RunBusyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))
    except RunPlanError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))
    verb = "ran again" if rerun_of else "started"
    activity.record(
        db, "run.rerun" if rerun_of else "run.started", f"{user.email} {verb} an analysis of {run.period_label} for {org.name}", actor=user,
        request=request, target_type="run", target_id=run.id,
        details={"preset": run.preset, "web_search": run.web_search, **({"rerun_of": str(rerun_of)} if rerun_of else {})},
    )
    await db.commit()
    await db.refresh(run)
    if get_settings().run_worker_in_api:
        # Start it now rather than at the next poll; if the worker loop claims it first, it runs it.
        background.add_task(start_now, sessionmaker, run.id)
    return _summary(run)


@router.post("/orgs/{org_id}/runs", response_model=RunSummary, status_code=status.HTTP_202_ACCEPTED, dependencies=START)
async def start_run(
    org_id: uuid.UUID, payload: RunCreate, request: Request, access: OrgMember, db: DbSession, sessionmaker: SessionMaker,
    background: BackgroundTasks, settings: AnalystSettings,
) -> RunSummary:
    """Queues the run (202) and starts it straight away. Poll GET /runs/{id} for progress."""
    body = payload.model_dump()
    if body["web_search"] is None:
        body["web_search"] = can_search(settings)
    return await _queue(access.org, RunRequest(**body), access.user, request, db, sessionmaker, background, settings)


@router.post("/runs/{run_id}/cancel", response_model=RunSummary)
async def cancel_run(run_id: uuid.UUID, request: Request, user: Starter, db: DbSession) -> RunSummary:
    """Stop a queued or running analysis. Items it already analysed are kept; no brief is written."""
    run = await _get(db, run_id, user)
    if not await cancel(db, run_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "This analysis has already finished.")
    activity.record(
        db, "run.cancelled", f"{user.email} cancelled the analysis of {run.period_label}",
        actor=user, request=request, target_type="run", target_id=run_id,
    )
    await db.commit()
    await db.refresh(run)
    return _summary(run)


@router.post("/runs/{run_id}/rerun", response_model=RunSummary, status_code=status.HTTP_202_ACCEPTED)
async def rerun(
    run_id: uuid.UUID, request: Request, user: Starter, db: DbSession, sessionmaker: SessionMaker, background: BackgroundTasks,
    settings: AnalystSettings,
) -> RunSummary:
    """Queue a new analysis with the same period, filters and options as an earlier one, reading
    the sources and competitors as they are now (competitors deleted since are left out)."""
    old = await _get(db, run_id, user)
    org = await db.get(Organization, old.organization_id)
    if org is None:  # deleted with its organization, so this cannot happen
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Analysis not found")
    try:
        req = request_from_run(old)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"The saved settings of this analysis can't be reused: {exc}")
    if req.competitor_ids:
        existing = set((await db.scalars(select(Competitor.id).where(Competitor.organization_id == org.id, Competitor.id.in_(req.competitor_ids)))).all())
        kept = [c for c in req.competitor_ids if c in existing]
        if not kept:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The competitors this analysis covered have all been deleted; start a new one.")
        req.competitor_ids = kept
    return await _queue(org, req, user, request, db, sessionmaker, background, settings, rerun_of=run_id)


@router.get("/orgs/{org_id}/runs", response_model=list[RunSummary], dependencies=READ)
async def list_runs(org_id: uuid.UUID, access: OrgMember, db: DbSession, limit: int = Query(100, ge=1, le=500)) -> list[RunSummary]:
    stmt = (
        select(AnalysisRun)
        .options(defer(AnalysisRun.content), defer(AnalysisRun.log))
        .where(AnalysisRun.organization_id == org_id)
        .order_by(AnalysisRun.created_at.desc())
        .limit(limit)
    )
    return [_summary(r) for r in (await db.scalars(stmt)).all()]


@router.get("/orgs/{org_id}/periods", response_model=list[PeriodOption], dependencies=READ)
async def list_periods(org_id: uuid.UUID, preset: str, access: OrgMember, count: int = Query(12, ge=1, le=60)) -> list[PeriodOption]:
    """The current week/month/quarter/year and the ones before it, for the run form."""
    cadence = PRESET_CADENCE.get(preset)
    if cadence is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "preset must be week, month, quarter or year")
    now = utcnow()
    return [PeriodOption(key=p.key, label=p.label[0].upper() + p.label[1:], current=p.end > now) for p in recent(cadence, count, now)]


@router.get("/runs/{run_id}", response_model=RunRead)
async def get_run(run_id: uuid.UUID, user: Reader, db: DbSession) -> RunSummary:
    return _summary(await _get(db, run_id, user), RunRead)


@router.delete("/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_run(run_id: uuid.UUID, request: Request, user: Starter, db: DbSession) -> None:
    run = await _get(db, run_id, user)
    if run.status in JobStatus.ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "This analysis is still running; cancel it first.")
    activity.record(db, "run.deleted", f"{user.email} deleted the brief for {run.period_label}", actor=user, request=request, target_type="run", target_id=run.id)
    await db.delete(run)
    await db.commit()


async def _finished(db: DbSession, run_id: uuid.UUID, user: User) -> tuple[AnalysisRun, Organization]:
    run = await _get(db, run_id, user)
    if not run.content:
        raise HTTPException(status.HTTP_409_CONFLICT, "This analysis has no brief yet")
    org = await db.get(Organization, run.organization_id)
    if org is None:  # the run is deleted with its organization, so this cannot happen
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Analysis not found")
    return run, org


@router.get("/runs/{run_id}/html", response_class=HTMLResponse)
async def brief_html(run_id: uuid.UUID, user: Reader, db: DbSession, download: bool = False) -> HTMLResponse:
    """The brief as one standalone HTML page, to share by email or open in a browser."""
    run, org = await _finished(db, run_id, user)
    headers = {"Content-Security-Policy": _BRIEF_CSP}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="competitive-brief-{run.period_start:%Y-%m-%d}.html"'
    return HTMLResponse(html_export(run, org), headers=headers)


@router.get("/runs/{run_id}/markdown", response_class=PlainTextResponse)
async def brief_markdown(run_id: uuid.UUID, user: Reader, db: DbSession) -> str:
    run, org = await _finished(db, run_id, user)
    return markdown_export(run, org)
