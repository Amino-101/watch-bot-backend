import re
import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, computed_field

from app.auth.permissions import Role
from app.core.time import as_utc, utcnow

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_email(value: str) -> str:
    value = value.strip().lower()
    if len(value) > 320 or not _EMAIL_RE.match(value):
        raise ValueError("Enter a valid email address.")
    return value


Email = Annotated[str, AfterValidator(normalize_email)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
# Always sent with its zone. SQLite hands back naive datetimes, which browsers would read as local time.
UtcDatetime = Annotated[datetime, AfterValidator(as_utc)]


class LoginRequest(BaseModel):
    email: Email
    password: str = Field(min_length=1, max_length=256, repr=False)


class SetupRequest(BaseModel):
    email: Email
    full_name: Name
    password: str = Field(min_length=1, max_length=256, repr=False)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256, repr=False)
    new_password: str = Field(min_length=1, max_length=256, repr=False)


class SetupStatus(BaseModel):
    needs_setup: bool


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str
    role: str
    is_active: bool
    must_change_password: bool
    auth_provider: str
    last_login_at: UtcDatetime | None
    created_at: UtcDatetime
    locked_until: datetime | None = Field(exclude=True, default=None)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def locked(self) -> bool:
        """Temporarily locked after too many wrong passwords."""
        until = as_utc(self.locked_until)
        return until is not None and until > utcnow()


class MeRead(UserRead):
    permissions: list[str]


class UserCreate(BaseModel):
    email: Email
    full_name: Name
    role: Role
    # Leave empty to have a strong temporary password generated.
    password: str | None = Field(default=None, max_length=256, repr=False)


class UserCreated(BaseModel):
    user: UserRead
    # Shown once to the admin, who hands it over; the user must change it at first sign-in.
    temporary_password: str


class UserUpdate(BaseModel):
    full_name: Name | None = None
    role: Role | None = None
    is_active: bool | None = None


class PasswordReset(BaseModel):
    temporary_password: str


class RoleRead(BaseModel):
    id: str
    label: str
    description: str
    permissions: list[str]


class ActivityRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: UtcDatetime
    actor_email: str | None
    action: str
    target_type: str | None
    target_id: str | None
    summary: str
    details: dict[str, Any] | None
    ip: str | None


class ActivityPage(BaseModel):
    items: list[ActivityRead]
    total: int
