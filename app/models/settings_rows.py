"""App-wide settings, one row each (they belong to the whole app, not to an organization)."""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

SINGLETON_ID = 1


class AnalystConfig(Base):
    """The analyst chosen in the app. When the row is absent, the ANALYST_* values from .env apply."""

    __tablename__ = "analyst_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=SINGLETON_ID)
    # A key of app.analyst.ANALYST_BACKENDS (anthropic, openai, google).
    provider: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(200))
    api_key_encrypted: Mapped[str] = mapped_column(Text)
    api_key_last4: Mapped[str] = mapped_column(String(4))
    # Reasoning effort; only Claude uses it.
    effort: Mapped[str] = mapped_column(String(10), default="medium", server_default="medium")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
