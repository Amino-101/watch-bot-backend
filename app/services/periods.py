"""Reporting periods. Weeks are ISO weeks (Monday to Sunday, UTC); a week belongs to the month and
quarter its Thursday falls in, the ISO rule, so every week rolls up into exactly one month."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

# One notion of "now" for the app: re-exported for the modules that import them from here.
from app.core.time import as_utc, utcnow

CADENCE_ORDER = ("weekly", "monthly", "quarterly", "yearly")
# Which lower-level reports a report rolls up.
CHILD_CADENCE = {"monthly": "weekly", "quarterly": "monthly", "yearly": "quarterly"}

_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]


def _midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


@dataclass(frozen=True)
class Period:
    cadence: str
    key: str
    start: datetime
    # Exclusive.
    end: datetime

    @property
    def label(self) -> str:
        if self.cadence == "weekly":
            last = (self.end - timedelta(days=1)).date()
            return f"week {self.key[-2:].lstrip('0')} ({self.start.date():%d %b} – {last:%d %b %Y})"
        if self.cadence == "monthly":
            return f"{_MONTHS[self.start.month - 1]} {self.start.year}"
        if self.cadence == "quarterly":
            return f"{self.key[-2:]} {self.start.year}"
        return self.key

    def contains(self, dt: datetime) -> bool:
        return self.start <= as_utc(dt) < self.end


def _week(year: int, week: int) -> Period:
    start = _midnight(date.fromisocalendar(year, week, 1))
    return Period("weekly", f"{year}-W{week:02d}", start, start + timedelta(days=7))


def _month(year: int, month: int) -> Period:
    start = datetime(year, month, 1, tzinfo=UTC)
    end = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=UTC)
    return Period("monthly", f"{year}-{month:02d}", start, end)


def _quarter(year: int, q: int) -> Period:
    start = datetime(year, 3 * (q - 1) + 1, 1, tzinfo=UTC)
    end = datetime(year + 1, 1, 1, tzinfo=UTC) if q == 4 else datetime(year, 3 * q + 1, 1, tzinfo=UTC)
    return Period("quarterly", f"{year}-Q{q}", start, end)


def _year(year: int) -> Period:
    return Period("yearly", str(year), datetime(year, 1, 1, tzinfo=UTC), datetime(year + 1, 1, 1, tzinfo=UTC))


def period_for(cadence: str, dt: datetime) -> Period:
    d = as_utc(dt).date()
    if cadence == "weekly":
        y, w, _ = d.isocalendar()
        return _week(y, w)
    if cadence == "monthly":
        return _month(d.year, d.month)
    if cadence == "quarterly":
        return _quarter(d.year, (d.month - 1) // 3 + 1)
    if cadence == "yearly":
        return _year(d.year)
    raise ValueError(f"Unknown cadence '{cadence}'")


def previous(p: Period) -> Period:
    return period_for(p.cadence, p.start - timedelta(seconds=1))


def last_closed(cadence: str, now: datetime | None = None) -> Period:
    return previous(period_for(cadence, now or utcnow()))


def parse_key(cadence: str, key: str) -> Period:
    patterns = {
        "weekly": (r"(\d{4})-W(\d{2})", lambda m: _week(int(m[1]), int(m[2]))),
        "monthly": (r"(\d{4})-(\d{2})", lambda m: _month(int(m[1]), int(m[2]))),
        "quarterly": (r"(\d{4})-Q([1-4])", lambda m: _quarter(int(m[1]), int(m[2]))),
        "yearly": (r"(\d{4})", lambda m: _year(int(m[1]))),
    }
    if cadence not in patterns:
        raise ValueError(f"Unknown cadence '{cadence}'")
    regex, build = patterns[cadence]
    m = re.fullmatch(regex, key.strip())
    if not m:
        raise ValueError(f"'{key}' is not a {cadence} period (e.g. 2026-W46, 2026-11, 2026-Q4, 2026)")
    try:
        return build(m)
    except ValueError as exc:
        raise ValueError(f"'{key}' is not a valid {cadence} period") from exc


def children(p: Period) -> list[Period]:
    """The lower-level periods a report rolls up (weeks by their Thursday)."""
    child = CHILD_CADENCE.get(p.cadence)
    if child is None:
        return []
    if child == "weekly":
        out, cursor = [], period_for("weekly", p.start)
        while cursor.start < p.end:
            if p.contains(cursor.start + timedelta(days=3)):
                out.append(cursor)
            cursor = period_for("weekly", cursor.end)
        return out
    out, cursor = [], period_for(child, p.start)
    while cursor.start < p.end:
        out.append(cursor)
        cursor = period_for(child, cursor.end)
    return out


def recent(cadence: str, count: int, now: datetime | None = None) -> list[Period]:
    """The current period first, then the ones before it."""
    p = period_for(cadence, now or utcnow())
    out = [p]
    for _ in range(count - 1):
        p = previous(p)
        out.append(p)
    return out


# ---------------------------------------------------------------- analysis presets

# What the run form offers, and the cadence each preset steps through.
PRESET_CADENCE = {"week": "weekly", "month": "monthly", "quarter": "quarterly", "year": "yearly"}


def preset_period(preset: str, key: str | None = None, now: datetime | None = None) -> Period:
    """A week, month, quarter or year by key (2026-W46, 2026-11, 2026-Q4, 2026); the current one when no key."""
    cadence = PRESET_CADENCE.get(preset)
    if cadence is None:
        raise ValueError(f"Unknown period '{preset}'; use week, month, quarter, year or custom")
    return parse_key(cadence, key) if key else period_for(cadence, now or utcnow())


def custom_period(start: date, end: date) -> Period:
    """From the start day to the end day, both included."""
    if end < start:
        raise ValueError("The end date is before the start date")
    return Period("custom", f"{start.isoformat()}..{end.isoformat()}", _midnight(start), _midnight(end) + timedelta(days=1))


def period_title(p: Period, now: datetime | None = None) -> str:
    """How a brief names its period: "November 2026", "Week 46 (9 – 15 Nov 2026)", "1 Sep – 10 Nov 2026"."""
    if p.cadence == "custom":
        last = (p.end - timedelta(days=1)).date()
        first = p.start.date()
        same_year = first.year == last.year
        text = f"{first.day} {first:%b}{'' if same_year else f' {first.year}'} – {last.day} {last:%b %Y}"
    else:
        text = p.label
        text = text[0].upper() + text[1:]
    return text + (" (so far)" if p.end > (now or utcnow()) else "")
