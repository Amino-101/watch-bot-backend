import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, Uuid, false, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class JobStatus:
    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"
    # Stopped by a user; work already done is kept.
    cancelled = "cancelled"

    ACTIVE = (pending, running)
    FINISHED = (completed, failed, cancelled)


class AnalysisRun(Base):
    """One competitive analysis: a period and filters in, an intelligence brief out.

    A run refreshes the sources, optionally searches the web, analyses what it found, then writes
    the brief. Progress counters are updated live so the UI can poll.

    The table is also the job queue: a run is created `pending`, a worker claims it (status
    `running`, its worker_id and a lease it keeps renewing), and a run whose lease ran out is
    known to be orphaned. At most one pending or running run per organization (a partial
    unique index), so two clicks can never start two runs.
    """

    __tablename__ = "analysis_runs"
    __table_args__ = (
        Index(
            "uq_analysis_runs_one_active",
            "organization_id",
            unique=True,
            sqlite_where=text("status IN ('pending', 'running')"),
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
        # A scheduled brief is queued once per period, however many workers tick at the same time.
        Index(
            "uq_analysis_runs_schedule_key",
            "organization_id",
            "schedule_key",
            unique=True,
            sqlite_where=text("schedule_key IS NOT NULL"),
            postgresql_where=text("schedule_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # week | month | quarter | year | custom
    preset: Mapped[str] = mapped_column(String(20))
    # "November 2026", "Week 46 (9 – 15 Nov 2026)", "1 Sep – 10 Nov 2026"
    period_label: Mapped[str] = mapped_column(String(100))
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Exclusive.
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # {"competitor_ids": [...] | null, "categories": [...] | null, "min_threat": 2, "include_standing": true}
    filters: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    refresh_sources: Mapped[bool] = mapped_column(Boolean, default=True)
    web_search: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # manual (Update now, Run again) or schedule; scheduled runs carry the period they cover ("weekly:2026-W47").
    trigger: Mapped[str] = mapped_column(String(20), default="manual", server_default="manual")
    schedule_key: Mapped[str | None] = mapped_column(String(40))

    status: Mapped[str] = mapped_column(String(20), default=JobStatus.pending, index=True)
    # queued | fetching | searching | analyzing | writing | done
    phase: Mapped[str] = mapped_column(String(20), default="queued")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The worker running it, and until when its claim holds (renewed while it works).
    worker_id: Mapped[str | None] = mapped_column(String(100))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sources_total: Mapped[int] = mapped_column(Integer, default=0)
    sources_done: Mapped[int] = mapped_column(Integer, default=0)
    sources_failed: Mapped[int] = mapped_column(Integer, default=0)
    items_found: Mapped[int] = mapped_column(Integer, default=0)
    items_new: Mapped[int] = mapped_column(Integer, default=0)
    items_baseline: Mapped[int] = mapped_column(Integer, default=0)
    sweep_new: Mapped[int] = mapped_column(Integer, default=0)
    to_analyze: Mapped[int] = mapped_column(Integer, default=0)
    analyzed: Mapped[int] = mapped_column(Integer, default=0)
    analyze_failed: Mapped[int] = mapped_column(Integer, default=0)
    # Per-source outcome: [{"source_id", "competitor", "label", "status", "found", "new", "error", "resolved"}].
    log: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    notes: Mapped[list[str]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(Text)

    # The brief: the analyst's synthesis plus the news cards and counts computed in code.
    content: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    stats: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    model: Mapped[str | None] = mapped_column(String(200))
    prompt_version: Mapped[str | None] = mapped_column(String(40))
