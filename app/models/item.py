import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid, false, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.competitor import Competitor


class IntelItem(Base):
    """One piece of competitor (or market) activity: a post, release, case study, event, press release..."""

    __tablename__ = "intel_items"
    __table_args__ = (
        UniqueConstraint("organization_id", "url_key", name="uq_intel_items_org_url"),
        Index("ix_intel_items_competitor_date", "competitor_id", "event_at"),
        Index("ix_intel_items_event_at", "event_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    # None for market news (analyst reports, industry studies) found by the market search.
    competitor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("competitors.id", ondelete="CASCADE"))
    source_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sources.id", ondelete="SET NULL"), index=True)
    # source (scraped), ai_sweep (found by an AI web search), market (AI market search) or manual (added by hand).
    origin: Mapped[str] = mapped_column(String(20), default="source")
    url: Mapped[str | None] = mapped_column(String(1000))
    # Normalised URL (no tracking params, fragment or trailing slash): one row per piece of content.
    url_key: Mapped[str] = mapped_column(String(1000))
    title: Mapped[str] = mapped_column(String(500))
    # Excerpt from the feed or page, and page text fetched for the analyst (both trimmed).
    snippet: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Where published_at came from: feed, page (meta tags), sitemap (lastmod; may be an edit date) or none.
    date_source: Mapped[str] = mapped_column(String(20), default="none")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # The date periods and reports use: published_at when known, else first_seen_at.
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Found on a source's very first scan: the existing archive, not something new this week.
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    # Analyst output (validated by app.analyst.contract.ItemAnalysis) and its prompt version.
    analysis: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    analysis_version: Mapped[str | None] = mapped_column(String(40))
    analyzed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    analysis_error: Mapped[str | None] = mapped_column(Text)
    # Copied out of `analysis` so runs can filter in SQL. signal is the threat level
    # (critical/high/watch/low), kind the category (product, strategy...), flags the matched themes.
    signal: Mapped[str | None] = mapped_column(String(10), index=True)
    kind: Mapped[str | None] = mapped_column(String(30))
    threat: Mapped[int | None] = mapped_column(Integer)
    flags: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")

    # Human triage.
    signal_override: Mapped[str | None] = mapped_column(String(10))
    starred: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    reviewed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    note: Mapped[str | None] = mapped_column(Text)

    competitor: Mapped["Competitor | None"] = relationship(back_populates="items")

    @property
    def effective_signal(self) -> str | None:
        return self.signal_override or self.signal
