"""The analyst: the LLM that turns competitor items into news cards and writes the brief.

Where to change what:
  * contract.py  - the fields it returns (JSON schemas + validation) and the category/verdict vocabularies.
  * prompt.py    - its instructions; bump ANALYST_PROMPT_VERSION on every change.
  * backends.py  - which model it is and how it's called (AI connection page, or ANALYST_* in .env).
  * engine.py    - the jobs: write cards, write the brief, search the web.
"""

from app.analyst.backends import ANALYST_BACKENDS, AnalystClient, build_analyst, ensure_analyst_configured
from app.analyst.contract import (
    BRIEF_SCHEMA,
    CATEGORIES,
    ITEM_BATCH_SCHEMA,
    PRIORITIES,
    TEAMS,
    VERDICTS,
    AnalystAccountError,
    AnalystError,
    BriefSynthesis,
    ItemAnalysis,
    level,
)
from app.analyst.engine import analyze_items, sweep_competitor, sweep_market, write_brief
from app.analyst.prompt import ANALYST_PROMPT_VERSION, OrgContext

__all__ = [
    "ANALYST_BACKENDS",
    "ANALYST_PROMPT_VERSION",
    "BRIEF_SCHEMA",
    "CATEGORIES",
    "ITEM_BATCH_SCHEMA",
    "PRIORITIES",
    "TEAMS",
    "VERDICTS",
    "AnalystAccountError",
    "AnalystClient",
    "AnalystError",
    "BriefSynthesis",
    "ItemAnalysis",
    "OrgContext",
    "analyze_items",
    "build_analyst",
    "ensure_analyst_configured",
    "level",
    "sweep_competitor",
    "sweep_market",
    "write_brief",
]
