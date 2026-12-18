import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.schemas.auth import UtcDatetime

# Profile lists (strengths, segments, themes, own phrases): short lines, a sensible number of them.
# They all go into every analyst prompt, so unbounded lists would also mean unbounded AI bills.
Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Lines = Annotated[list[Line], Field(max_length=50)]
# Automatic briefs: off, last week's every Monday, last month's on the 1st.
Schedule = Literal["off", "weekly", "monthly"]


class PlaybookEntry(BaseModel):
    claim: str = Field(max_length=500)
    response: str = Field(max_length=2000)


class OrganizationBase(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    company: str = Field(min_length=1, max_length=200)
    website: str | None = Field(default=None, max_length=500)
    market: str = Field(default="", max_length=300)
    offering: str = Field(default="", max_length=20000)
    strengths: Lines = []
    segments: Lines = []
    themes: Lines = []
    our_terms: Lines = []
    playbook: Annotated[list[PlaybookEntry], Field(max_length=50)] = []


class OrganizationCreate(OrganizationBase):
    pass


class OrganizationUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    company: str | None = Field(default=None, min_length=1, max_length=200)
    website: str | None = Field(default=None, max_length=500)
    market: str | None = Field(default=None, max_length=300)
    offering: str | None = Field(default=None, max_length=20000)
    strengths: Lines | None = None
    segments: Lines | None = None
    themes: Lines | None = None
    our_terms: Lines | None = None
    playbook: Annotated[list[PlaybookEntry], Field(max_length=50)] | None = None
    schedule: Schedule | None = None


class OrganizationRead(OrganizationBase):
    model_config = ConfigDict(from_attributes=True)

    schedule: Schedule = "off"

    id: uuid.UUID
    created_at: datetime
    updated_at: datetime | None = None
    competitors_count: int = 0
    sources_count: int = 0
    runs_count: int = 0
    # The signed-in user's role here; None for an admin who is not a member.
    my_role: str | None = None


# ---------------------------------------------------------------- members

MemberRole = Literal["owner", "member"]


class MemberRead(BaseModel):
    user_id: uuid.UUID
    email: str
    full_name: str
    # The account's app-wide role (admin | marketing | executive), for context in the UI.
    user_role: str
    role: MemberRole
    created_at: UtcDatetime


class MemberAdd(BaseModel):
    email: str = Field(max_length=320)
    role: MemberRole = "member"


class MemberUpdate(BaseModel):
    role: MemberRole
