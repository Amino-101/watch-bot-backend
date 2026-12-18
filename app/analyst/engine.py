"""The analyst jobs: write a card per item, write the brief around the cards, and search the web."""

import json
import re
from typing import Any

from pydantic import ValidationError

from app.analyst.backends import AnalystClient
from app.analyst.contract import (
    BRIEF_SCHEMA,
    ITEM_BATCH_SCHEMA,
    AnalystError,
    BriefSynthesis,
    ItemAnalysis,
    SweepFinding,
)
from app.analyst.prompt import (
    OrgContext,
    brief_system_prompt,
    brief_user_prompt,
    item_system_prompt,
    item_user_prompt,
    market_prompt,
    sweep_prompt,
)


async def analyze_items(analyst: AnalystClient, org: OrgContext, items: list[dict[str, Any]]) -> dict[str, ItemAnalysis]:
    """Write cards for a batch in one request. Returns them by ref; refs the model skipped are missing.
    Themes are kept only when they are the organization's own (the model may paraphrase)."""
    raw = await analyst.json(item_system_prompt(org), item_user_prompt(items), ITEM_BATCH_SCHEMA, "item_analyses")
    wanted = {it["ref"] for it in items}
    known = {t.lower(): t for t in org.themes}
    out: dict[str, ItemAnalysis] = {}
    for entry in raw.get("items") or []:
        try:
            parsed = ItemAnalysis.model_validate(entry)
        except ValidationError:
            continue
        if parsed.ref in wanted:
            parsed.themes = list(dict.fromkeys(known[t.lower()] for t in parsed.themes if t.lower() in known))
            out[parsed.ref] = parsed
    return out


async def write_brief(
    analyst: AnalystClient, org: OrgContext, preset: str, period_label: str, cards: list[dict[str, Any]], quiet: list[str], standing: int
) -> BriefSynthesis:
    raw = await analyst.json(
        brief_system_prompt(org, preset), brief_user_prompt(period_label, cards, quiet, standing), BRIEF_SCHEMA, "intel_brief"
    )
    try:
        return BriefSynthesis.model_validate(raw)
    except ValidationError as exc:
        raise AnalystError(f"The analyst's brief did not match the expected shape: {exc.errors()[:3]}") from exc


def _json_array(text: str) -> list[Any]:
    """The first JSON array in a free-text answer (search answers can't be schema-constrained everywhere)."""
    body = text.split("\n\nSources:\n", 1)[0]
    fenced = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", body, re.S)
    candidates = [fenced.group(1)] if fenced else []
    start, end = body.find("["), body.rfind("]")
    if start != -1 and end > start:
        candidates.append(body[start : end + 1])
    for c in candidates:
        try:
            data = json.loads(c)
        except ValueError:
            continue
        if isinstance(data, list):
            return data
    raise AnalystError("The web search answer contained no JSON list")


async def sweep_competitor(
    analyst: AnalystClient, competitor: str, website: str | None, start: str, end: str, watch_notes: str | None
) -> tuple[list[SweepFinding], bool]:
    """(findings, searched). Findings without a real http(s) URL are dropped: nothing is taken on trust."""
    return await _search(analyst, sweep_prompt(competitor, website, start, end, watch_notes))


async def sweep_market(analyst: AnalystClient, org: OrgContext, start: str, end: str) -> tuple[list[SweepFinding], bool]:
    return await _search(analyst, market_prompt(org, start, end))


async def _search(analyst: AnalystClient, prompt: str) -> tuple[list[SweepFinding], bool]:
    answer = await analyst.search(prompt)
    findings = []
    for entry in _json_array(answer.text):
        try:
            f = SweepFinding.model_validate(entry)
        except ValidationError:
            continue
        if f.url.startswith(("http://", "https://")) and f.title.strip():
            findings.append(f)
    return findings, answer.searched
