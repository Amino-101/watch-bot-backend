import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid, func, true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.item import IntelItem
    from app.models.organization import Organization


class Competitor(Base):
    __tablename__ = "competitors"
    __table_args__ = (UniqueConstraint("organization_id", "name", name="uq_competitors_org_name"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    # Free text so new groupings need no migration; the UI suggests the usual ones
    # (Enterprise software & SaaS, Analytics consultancies, Open-source & tech).
    segment: Mapped[str] = mapped_column(String(100), default="Other")
    website: Mapped[str | None] = mapped_column(String(500))
    # Products and positioning, e.g. "GPS Enterprise (ADAPTA, AMP, PROPHET)".
    description: Mapped[str | None] = mapped_column(Text)
    # What to look out for; given to the analyst, e.g. "Forrester/Gartner recognition".
    watch_notes: Mapped[str | None] = mapped_column(Text)
    # 1 = core rival, 2 = watch, 3 = peripheral. Orders lists and weighs the reports.
    priority: Mapped[int] = mapped_column(Integer, default=2, server_default="2")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    organization: Mapped["Organization"] = relationship(back_populates="competitors")
    sources: Mapped[list["Source"]] = relationship(
        back_populates="competitor", cascade="all, delete-orphan", order_by="Source.created_at"
    )
    items: Mapped[list["IntelItem"]] = relationship(back_populates="competitor", passive_deletes=True)


class Source(Base):
    """One place WatchBot reads: an RSS/Atom feed, a sitemap, or a listing page."""

    __tablename__ = "sources"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    competitor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("competitors.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(200))
    url: Mapped[str] = mapped_column(String(1000))
    # auto | rss | sitemap | html (see app.scraper). auto works out the best way on every scan.
    kind: Mapped[str] = mapped_column(String(20), default="auto")
    # Optional: only keep links whose URL contains this text (or matches it as a regex), e.g. "/articles/".
    include_pattern: Mapped[str | None] = mapped_column(String(300))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # Health of the last check, shown in the UI so broken sources are visible rather than silent.
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str] = mapped_column(String(20), default="never", server_default="never")
    last_error: Mapped[str | None] = mapped_column(Text)
    # How the last auto check actually read it, e.g. "rss https://site.com/feed/".
    resolved: Mapped[str | None] = mapped_column(String(1100))
    last_item_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # False until the first successful scan. Items found then are the archive, not news.
    seeded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    competitor: Mapped[Competitor] = relationship(back_populates="sources")
