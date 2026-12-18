"""One notion of "now" for the whole app: timezone-aware UTC.

SQLite hands back naive datetimes even for DateTime(timezone=True) columns, while Postgres
returns aware ones. Comparing the two raises TypeError, so every stored timestamp that is
compared goes through `as_utc` first.
"""

from datetime import UTC, datetime
from typing import overload


def utcnow() -> datetime:
    return datetime.now(UTC)


@overload
def as_utc(value: datetime) -> datetime: ...
@overload
def as_utc(value: None) -> None: ...
def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
