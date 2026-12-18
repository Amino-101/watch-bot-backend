from datetime import UTC, date, datetime

import pytest

from app.analyst import BRIEF_SCHEMA, ITEM_BATCH_SCHEMA, BriefSynthesis, ItemAnalysis
from app.services.periods import children, custom_period, last_closed, parse_key, period_for, period_title, preset_period, previous, recent

NOW = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)  # a Thursday in ISO week 46


def test_period_keys():
    assert period_for("weekly", NOW).key == "2026-W46"
    assert period_for("monthly", NOW).key == "2026-11"
    assert period_for("quarterly", NOW).key == "2026-Q4"
    assert period_for("yearly", NOW).key == "2026"


def test_week_bounds_and_label():
    w = period_for("weekly", NOW)
    assert w.start == datetime(2026, 11, 9, tzinfo=UTC)
    assert w.end == datetime(2026, 11, 16, tzinfo=UTC)
    assert w.label == "week 46 (09 Nov – 15 Nov 2026)"


def test_last_closed_periods():
    assert last_closed("weekly", NOW).key == "2026-W45"
    assert last_closed("monthly", NOW).key == "2026-10"
    assert last_closed("quarterly", NOW).key == "2026-Q3"
    assert last_closed("yearly", NOW).key == "2025"
    assert previous(parse_key("weekly", "2027-W01")).key == "2026-W53"


def test_weeks_roll_up_into_the_month_of_their_thursday():
    # 2026-06-29 is a Monday; that week's Thursday is 2 July, so it belongs to July, not June.
    june = [p.key for p in children(parse_key("monthly", "2026-06"))]
    assert june == ["2026-W23", "2026-W24", "2026-W25", "2026-W26"]
    assert "2026-W27" in [p.key for p in children(parse_key("monthly", "2026-07"))]
    assert [p.key for p in children(parse_key("quarterly", "2026-Q4"))] == ["2026-10", "2026-11", "2026-12"]
    assert [p.key for p in children(parse_key("yearly", "2026"))] == ["2026-Q1", "2026-Q2", "2026-Q3", "2026-Q4"]


def test_parse_key_rejects_wrong_shapes():
    with pytest.raises(ValueError):
        parse_key("monthly", "2026-W46")
    with pytest.raises(ValueError):
        parse_key("weekly", "2026-W60")


def test_recent_starts_with_current():
    assert [p.key for p in recent("quarterly", 3, NOW)] == ["2026-Q4", "2026-Q3", "2026-Q2"]


def test_schemas_match_the_validators():
    """The JSON schema sent to the model and the Pydantic model that validates it must agree."""
    item_props = ITEM_BATCH_SCHEMA["properties"]["items"]["items"]
    assert set(item_props["required"]) == set(ItemAnalysis.model_fields)
    assert set(BRIEF_SCHEMA["required"]) == set(BriefSynthesis.model_fields)


def test_presets_and_titles():
    assert preset_period("month", None, NOW).key == "2026-11"
    assert preset_period("week", "2026-W45").key == "2026-W45"
    assert period_title(preset_period("month", "2026-10"), NOW) == "October 2026"
    assert period_title(preset_period("month", None, NOW), NOW) == "November 2026 (so far)"
    custom = custom_period(date(2026, 9, 1), date(2026, 11, 10))
    assert (custom.start.day, custom.end.day) == (1, 11)  # the end day is included
    assert period_title(custom, NOW) == "1 Sep – 10 Nov 2026"
    with pytest.raises(ValueError):
        preset_period("fortnight")
