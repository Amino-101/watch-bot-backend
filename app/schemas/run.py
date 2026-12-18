import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Preset = Literal["week", "month", "quarter", "year", "custom"]


class RunCreate(BaseModel):
    preset: Preset = "month"
    # Which week/month/quarter/year (2026-W46, 2026-11, 2026-Q4, 2026); the current one when empty.
    period_key: str | None = None
    # Custom period, both days included.
    start: date | None = None
    end: date | None = None
    # Empty or missing means every active competitor.
    competitor_ids: list[uuid.UUID] | None = None
    categories: list[str] | None = None
    # 1 keeps every relevant item; the brief view hides routine ones (threat 1) until asked.
    min_threat: int = Field(default=1, ge=1, le=5)
    include_standing: bool = True
    refresh_sources: bool = True
    # None: use web search whenever the connected AI offers it.
    web_search: bool | None = None


class RunSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    preset: str
    period_label: str
    period_start: datetime
    period_end: datetime
    filters: dict[str, Any]
    refresh_sources: bool
    web_search: bool
    trigger: str = "manual"
    status: str
    phase: str
    created_at: datetime
    finished_at: datetime | None
    sources_total: int
    sources_done: int
    sources_failed: int
    items_found: int
    items_new: int
    sweep_new: int
    to_analyze: int
    analyzed: int
    analyze_failed: int
    notes: list[str]
    error: str | None
    model: str | None
    # Headline numbers for the history list (from the brief, or its stats in list views).
    counts: dict[str, int] = {}
    cards: int = 0


class RunRead(RunSummary):
    log: list[dict[str, Any]]
    content: dict[str, Any] | None
    stats: dict[str, Any]
    prompt_version: str | None


class PeriodOption(BaseModel):
    key: str
    label: str
    current: bool
