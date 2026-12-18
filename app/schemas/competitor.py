import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.organization import OrganizationUpdate
from app.scraper import SOURCE_KINDS


def _kind(v: str) -> str:
    if v not in SOURCE_KINDS:
        raise ValueError(f"Unknown source type '{v}'; use one of {', '.join(SOURCE_KINDS)}")
    return v


# Repetition inside a repeated group, e.g. (a+)+ or (\w*)*: the shapes that make regex matching
# take exponential time. Patterns run against every URL a source lists, so they are refused.
_NESTED_REPEAT = re.compile(r"\([^()]*[+*}][^()]*\)[+*{]")
MAX_SOURCES_PER_COMPETITOR = 20
MAX_IMPORT_COMPETITORS = 200


def _pattern(v: str | None) -> str | None:
    if v is None or not v.strip():
        return None
    v = v.strip()
    if _NESTED_REPEAT.search(v):
        raise ValueError("This pattern repeats a repeated group, which can make matching very slow; simplify it")
    return v


def _url(v: str) -> str:
    v = v.strip()
    if not v.startswith(("http://", "https://")):
        raise ValueError("Use a full URL starting with https://")
    return v


class SourceBase(BaseModel):
    label: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=8, max_length=1000)
    kind: str = "auto"
    include_pattern: str | None = Field(default=None, max_length=300)
    is_active: bool = True

    @field_validator("kind")
    @classmethod
    def known_kind(cls, v: str) -> str:
        return _kind(v)

    @field_validator("url")
    @classmethod
    def full_url(cls, v: str) -> str:
        return _url(v)

    @field_validator("include_pattern")
    @classmethod
    def safe_pattern(cls, v: str | None) -> str | None:
        return _pattern(v)


class SourceCreate(SourceBase):
    pass


class SourceUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=200)
    url: str | None = Field(default=None, min_length=8, max_length=1000)
    kind: str | None = None
    include_pattern: str | None = Field(default=None, max_length=300)
    is_active: bool | None = None

    @field_validator("kind")
    @classmethod
    def known_kind(cls, v: str | None) -> str | None:
        return None if v is None else _kind(v)

    @field_validator("url")
    @classmethod
    def full_url(cls, v: str | None) -> str | None:
        return None if v is None else _url(v)

    @field_validator("include_pattern")
    @classmethod
    def safe_pattern(cls, v: str | None) -> str | None:
        return _pattern(v)


class SourceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    competitor_id: uuid.UUID
    label: str
    url: str
    kind: str
    include_pattern: str | None
    is_active: bool
    last_checked_at: datetime | None
    last_status: str
    last_error: str | None
    resolved: str | None
    last_item_count: int
    seeded: bool


class SourceTest(BaseModel):
    url: str = Field(min_length=8, max_length=1000)
    kind: str = "auto"
    include_pattern: str | None = Field(default=None, max_length=300)

    @field_validator("kind")
    @classmethod
    def known_kind(cls, v: str) -> str:
        return _kind(v)

    @field_validator("url")
    @classmethod
    def full_url(cls, v: str) -> str:
        return _url(v)

    @field_validator("include_pattern")
    @classmethod
    def safe_pattern(cls, v: str | None) -> str | None:
        return _pattern(v)


class PreviewItem(BaseModel):
    url: str
    title: str
    published_at: datetime | None
    date_source: str
    snippet: str | None


class SourceTestResult(BaseModel):
    ok: bool
    kind: str | None = None
    resolved_url: str | None = None
    count: int = 0
    dated: int = 0
    items: list[PreviewItem] = []
    error: str | None = None


class CompetitorBase(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    segment: str = Field(default="Other", max_length=100)
    website: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=5000)
    watch_notes: str | None = Field(default=None, max_length=2000)
    priority: int = Field(default=2, ge=1, le=3)
    is_active: bool = True


class CompetitorCreate(CompetitorBase):
    sources: list[SourceCreate] = Field(default=[], max_length=MAX_SOURCES_PER_COMPETITOR)


class CompetitorUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    segment: str | None = Field(default=None, max_length=100)
    website: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=5000)
    watch_notes: str | None = Field(default=None, max_length=2000)
    priority: int | None = Field(default=None, ge=1, le=3)
    is_active: bool | None = None


class CompetitorStats(BaseModel):
    items_total: int = 0
    items_30d: int = 0
    last_item_at: datetime | None = None
    # Highest threat the analyst gave any item in the last 90 days.
    max_threat_90d: int | None = None


class CompetitorRead(CompetitorBase):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    created_at: datetime
    sources: list[SourceRead]
    stats: CompetitorStats = CompetitorStats()


# ---------------------------------------------------------------- import / export


class ImportSource(BaseModel):
    label: str | None = Field(default=None, max_length=200)
    url: str = Field(min_length=8, max_length=1000)
    kind: str = "auto"
    include_pattern: str | None = Field(default=None, max_length=300)

    @field_validator("kind")
    @classmethod
    def known_kind(cls, v: str) -> str:
        return _kind(v)

    @field_validator("url")
    @classmethod
    def full_url(cls, v: str) -> str:
        return _url(v)

    @field_validator("include_pattern")
    @classmethod
    def safe_pattern(cls, v: str | None) -> str | None:
        return _pattern(v)


class ImportCompetitor(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    segment: str | None = Field(default=None, max_length=100)
    website: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=5000)
    watch_notes: str | None = Field(default=None, max_length=2000)
    priority: int | None = Field(default=None, ge=1, le=3)
    sources: list[ImportSource] = Field(default=[], max_length=MAX_SOURCES_PER_COMPETITOR)


class ImportPayload(BaseModel):
    """The watch list file: competitors with their sources, and optionally the organization profile."""

    # Every profile field is optional here: an AI asked for part of the profile may leave the rest out,
    # and only the fields given are changed.
    organization: OrganizationUpdate | None = None
    competitors: list[ImportCompetitor] = Field(default=[], max_length=MAX_IMPORT_COMPETITORS)
    dry_run: bool = False


class ImportPlanRow(BaseModel):
    """What an import does to one competitor, for the preview before applying it."""

    name: str
    action: Literal["create", "update"]
    sources_new: list[str] = []
    sources_skipped: int = 0


class ImportResult(BaseModel):
    dry_run: bool
    competitors_created: int
    competitors_updated: int
    sources_created: int
    sources_skipped: int
    profile_updated: bool
    plan: list[ImportPlanRow] = []
