import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, DateTime, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.competitor import Competitor


class Organization(Base):
    """A workspace: the company we analyse the market for, its competitors, and its analyses.

    Everything the analyst says about "us" (our equivalent, gaps, wins) comes from these fields.
    """

    __tablename__ = "organizations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # The workspace label, usually the company name.
    name: Mapped[str] = mapped_column(String(200), unique=True)
    # Our company as reports should name it, e.g. "Northwind Tasks".
    company: Mapped[str] = mapped_column(String(200))
    website: Mapped[str | None] = mapped_column(String(500))
    # The market we compete in, e.g. "Marketing mix modelling (MMM) software". Used for the market search.
    market: Mapped[str] = mapped_column(String(300), default="", server_default="")
    # What we sell: products, how they are delivered (free text).
    offering: Mapped[str] = mapped_column(Text, default="", server_default="")
    # ["White-box transparency: every parameter inspectable", ...]
    strengths: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    # Customer segments we sell to.
    segments: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    # Themes the analyst tags and reports track: "Agentic AI", "Snowflake integrations"...
    themes: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    # Our own phrases; worth knowing when a competitor starts using them.
    our_terms: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    # Answers sales already uses: [{"claim": "Meridian is free", "response": "It's a library, not a product..."}]
    playbook: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, server_default="[]")
    # Automatic briefs: off | weekly (last week's, every Monday) | monthly (last month's, on the 1st).
    schedule: Mapped[str] = mapped_column(String(20), default="off", server_default="off")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    competitors: Mapped[list["Competitor"]] = relationship(
        back_populates="organization", cascade="all, delete-orphan", passive_deletes=True
    )
