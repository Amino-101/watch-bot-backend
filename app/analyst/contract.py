"""What the analyst must return. The JSON schemas are sent to the model; the Pydantic models
validate and clamp what comes back. Keep the two in sync (a test checks this).

Two calls make a brief:
  * ItemAnalysis, once per item: each item becomes a news card (claim, our equivalent, verdicts).
  * BriefSynthesis, once per run: the market snapshot, key figures, deep dives and recommendations.
    The news matrix and the threat counts are built in code from the cards, so every brief has
    the same shape whatever the model writes.
"""

from typing import Any, Literal

from pydantic import BaseModel, field_validator


class AnalystError(RuntimeError):
    pass


class AnalystAccountError(AnalystError):
    """The analyst's API account refused (key, credit, spend limit): nothing more can be analysed."""


CATEGORIES = ("product", "strategy", "partnership", "analyst", "methodology", "customer", "event")
VERDICTS = ("gap", "parity", "win", "watch")
TEAMS = ("product", "sales", "marketing", "leadership")
PRIORITIES = ("high", "medium", "low")
# Threat 1-5 as the brief names it.
LEVELS = {5: "critical", 4: "high", 3: "watch", 2: "low", 1: "low"}


def level(threat: int | None) -> str | None:
    return LEVELS.get(threat) if threat else None


def _clamp_threat(v: Any) -> int:
    try:
        return min(5, max(1, round(float(v))))
    except (TypeError, ValueError):
        return 1


class Delta(BaseModel):
    verdict: Literal["gap", "parity", "win", "watch"]
    text: str


class ItemAnalysis(BaseModel):
    ref: str
    # False for pages that are not competitor or market activity (careers page, cookie policy...).
    relevant: bool
    headline: str
    # When it happened, as precisely as the text says: "Sep 21, 2026", "Q1 2026", "".
    date_label: str
    category: str
    threat: int
    # What the competitor claims or did, factually.
    claim: str
    # Our closest equivalent, or "" when we have none.
    our_equivalent: str
    deltas: list[Delta]
    themes: list[str]
    customers_named: list[str]
    # One line sales could use, or "".
    sales_line: str

    @field_validator("threat", mode="before")
    @classmethod
    def clamp_threat(cls, v: Any) -> int:
        return _clamp_threat(v)

    @field_validator("category")
    @classmethod
    def known_category(cls, v: str) -> str:
        return v if v in CATEGORIES else "strategy"


def _str_array() -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string"}}


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


ITEM_PROPERTIES: dict[str, Any] = {
    "ref": {"type": "string"},
    "relevant": {"type": "boolean"},
    "headline": {"type": "string"},
    "date_label": {"type": "string"},
    "category": {"type": "string", "enum": list(CATEGORIES)},
    "threat": {"type": "integer"},
    "claim": {"type": "string"},
    "our_equivalent": {"type": "string"},
    "deltas": {"type": "array", "items": _obj({"verdict": {"type": "string", "enum": list(VERDICTS)}, "text": {"type": "string"}})},
    "themes": _str_array(),
    "customers_named": _str_array(),
    "sales_line": {"type": "string"},
}
ITEM_BATCH_SCHEMA: dict[str, Any] = _obj({"items": {"type": "array", "items": _obj(ITEM_PROPERTIES)}})


# ---------------------------------------------------------------- the brief


class KeyFigure(BaseModel):
    value: str
    label: str
    # The card (c3) or item the figure comes from; figures without a valid ref are dropped.
    ref: str


class Merge(BaseModel):
    """Cards that report the same news (a blog post, its press release and the GitHub release)."""

    refs: list[str]
    headline: str


class DeepDive(BaseModel):
    title: str
    them_label: str
    them: str
    us_label: str
    us: str
    verdict: Literal["gap", "parity", "win", "watch"]
    verdict_text: str
    refs: list[str]


class RecItem(BaseModel):
    priority: Literal["high", "medium", "low"]
    # Short bold lead-in, e.g. "vs. Haus Architect" or "Analyst gap"; may be "".
    lead: str
    text: str


class TeamRecs(BaseModel):
    team: Literal["product", "sales", "marketing", "leadership"]
    items: list[RecItem]


class BriefSynthesis(BaseModel):
    snapshot: str
    key_figures: list[KeyFigure]
    merges: list[Merge]
    deep_dives: list[DeepDive]
    recommendations: list[TeamRecs]
    watch_next: list[str]


_REC_ITEM = _obj(
    {
        "priority": {"type": "string", "enum": list(PRIORITIES)},
        "lead": {"type": "string"},
        "text": {"type": "string"},
    }
)

BRIEF_SCHEMA: dict[str, Any] = _obj(
    {
        "snapshot": {"type": "string"},
        "key_figures": {"type": "array", "items": _obj({"value": {"type": "string"}, "label": {"type": "string"}, "ref": {"type": "string"}})},
        "merges": {"type": "array", "items": _obj({"refs": _str_array(), "headline": {"type": "string"}})},
        "deep_dives": {
            "type": "array",
            "items": _obj(
                {
                    "title": {"type": "string"},
                    "them_label": {"type": "string"},
                    "them": {"type": "string"},
                    "us_label": {"type": "string"},
                    "us": {"type": "string"},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "verdict_text": {"type": "string"},
                    "refs": _str_array(),
                }
            ),
        },
        "recommendations": {
            "type": "array",
            "items": _obj({"team": {"type": "string", "enum": list(TEAMS)}, "items": {"type": "array", "items": _REC_ITEM}}),
        },
        "watch_next": _str_array(),
    }
)


# ---------------------------------------------------------------- web search


class SweepFinding(BaseModel):
    title: str
    url: str
    published: str = ""
    snippet: str = ""
