"""Deployment facts the UI needs (providers, vocabularies) and the app-wide AI connection.

The analyst can be set from the AI connection page (stored in the database) or from ANALYST_* in .env;
the app setting wins. Anyone signed in can read the analyst setup; only admins change or test it
(the key is shared by every organization).
"""

import re
import time
from datetime import datetime
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.analyst import (
    ANALYST_BACKENDS,
    ANALYST_PROMPT_VERSION,
    CATEGORIES,
    TEAMS,
    VERDICTS,
    AnalystError,
    OrgContext,
    analyze_items,
    build_analyst,
)
from app.analyst.calibration import calibrate
from app.api.deps import DbSession
from app.auth import activity
from app.auth.deps import require
from app.auth.permissions import Permission
from app.core.config import Settings, get_settings
from app.core.security import EncryptionError, encrypt_secret
from app.models import SINGLETON_ID, AnalystConfig, User
from app.providers import PROVIDERS, LLMCallError
from app.services.app_settings import apply_analyst_config, load_analyst_config

router = APIRouter(tags=["meta"])
ANALYST_READ = [Depends(require(Permission.ANALYST_READ))]
AnalystAdmin = Annotated[User, Depends(require(Permission.ANALYST_WRITE))]

Effort = Literal["low", "medium", "high", "xhigh", "max"]


class ProviderInfo(BaseModel):
    id: str
    label: str
    description: str
    suggested_models: list[str]
    free_tier_models: list[str] = []
    key_url: str
    supports_web_search: bool


class AnalystInfo(BaseModel):
    provider: str
    model: str
    prompt_version: str
    configured: bool
    # "app" when chosen on the AI connection page, "env" when it comes from the backend .env file.
    source: Literal["app", "env"]
    api_key_last4: str | None
    effort: str
    backends: list[str]
    can_search: bool
    updated_at: datetime | None = None
    error: str | None = None


class AnalystConfigUpdate(BaseModel):
    provider: str
    model: str = Field(min_length=1, max_length=200)
    # Omit to keep the key already in use for this provider.
    api_key: str | None = Field(default=None, min_length=8, repr=False)
    effort: Effort = "medium"


class AnalystTestResult(BaseModel):
    model: str
    seconds: float
    threat: int
    category: str
    headline: str


class Vocab(BaseModel):
    categories: list[str]
    verdicts: list[str]
    teams: list[str]


@router.get("/providers", response_model=list[ProviderInfo], dependencies=ANALYST_READ)
async def list_providers() -> list[ProviderInfo]:
    """Providers that can act as the analyst."""
    return [
        ProviderInfo(
            id=p.id,
            label=p.label,
            description=p.description,
            suggested_models=list(p.suggested_models),
            free_tier_models=list(p.free_tier_models),
            key_url=p.key_url,
            supports_web_search=p.supports_web_search,
        )
        for p in PROVIDERS.values()
        if p.id in ANALYST_BACKENDS
    ]


@router.get("/vocab", response_model=Vocab, dependencies=[Depends(require(Permission.RESULTS_READ))])
async def vocab() -> Vocab:
    return Vocab(categories=list(CATEGORIES), verdicts=list(VERDICTS), teams=list(TEAMS))


def _info(config: AnalystConfig | None) -> AnalystInfo:
    base = get_settings()
    error = None
    try:
        settings = apply_analyst_config(config, base)
    except AnalystError as exc:
        settings, error = base, str(exc)
    key = settings.analyst_api_key if error is None else ""
    provider = config.provider if config else settings.analyst_provider
    return AnalystInfo(
        provider=provider,
        model=config.model if config else settings.analyst_model,
        prompt_version=ANALYST_PROMPT_VERSION,
        configured=error is None and bool(key) and settings.analyst_provider in ANALYST_BACKENDS,
        source="app" if config else "env",
        api_key_last4=config.api_key_last4 if config else (key[-4:] if key else None),
        effort=config.effort if config else settings.analyst_effort,
        backends=sorted(ANALYST_BACKENDS),
        can_search=bool(PROVIDERS.get(provider) and PROVIDERS[provider].supports_web_search),
        updated_at=config.updated_at if config else None,
        error=error,
    )


@router.get("/analyst", response_model=AnalystInfo, dependencies=ANALYST_READ)
async def analyst_info(db: DbSession) -> AnalystInfo:
    return _info(await load_analyst_config(db))


def _current(config: AnalystConfig | None) -> Settings:
    try:
        return apply_analyst_config(config)
    except AnalystError:
        return get_settings()  # unreadable saved key: a new one must be entered


def _candidate(payload: AnalystConfigUpdate, current: Settings) -> Settings:
    """The analyst the form describes. Without a new key, the key in use is reused only for the
    same provider (a Claude key can't sign Gemini requests)."""
    if payload.provider not in ANALYST_BACKENDS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"'{payload.provider}' can't be the analyst; use one of {sorted(ANALYST_BACKENDS)}"
        )
    key = payload.api_key.strip() if payload.api_key else None
    if not key:
        if current.analyst_provider != payload.provider or not current.analyst_api_key:
            label = PROVIDERS[payload.provider].label if payload.provider in PROVIDERS else payload.provider
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Enter a {label} API key for the analyst.")
        key = current.analyst_api_key
    return current.model_copy(
        update={
            "analyst_provider": payload.provider,
            "analyst_model": payload.model.strip(),
            "analyst_api_key": key,
            "analyst_effort": payload.effort,
        }
    )


@router.put("/analyst", response_model=AnalystInfo)
async def save_analyst(payload: AnalystConfigUpdate, request: Request, user: AnalystAdmin, db: DbSession) -> AnalystInfo:
    config = await load_analyst_config(db)
    candidate = _candidate(payload, _current(config))
    try:
        encrypted = encrypt_secret(candidate.analyst_api_key)
    except EncryptionError as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc))
    if config is None:
        config = AnalystConfig(id=SINGLETON_ID)
        db.add(config)
    config.provider = candidate.analyst_provider
    config.model = candidate.analyst_model
    config.api_key_encrypted = encrypted
    config.api_key_last4 = candidate.analyst_api_key[-4:]
    config.effort = candidate.analyst_effort
    activity.record(
        db, "analyst.updated", f"{user.email} set the analyst to {config.provider} / {config.model}", actor=user, request=request,
        target_type="analyst", details={"provider": config.provider, "model": config.model, "new_key": bool(payload.api_key)},
    )
    await db.commit()
    await db.refresh(config)
    return _info(config)


@router.delete("/analyst", response_model=AnalystInfo)
async def reset_analyst(request: Request, user: AnalystAdmin, db: DbSession) -> AnalystInfo:
    """Forget the analyst saved in the app and go back to the .env values."""
    if config := await load_analyst_config(db):
        await db.delete(config)
        activity.record(db, "analyst.reset", f"{user.email} reset the analyst to the server defaults", actor=user, request=request, target_type="analyst")
        await db.commit()
    return _info(None)


# A tiny known case: the analyst must turn it into a valid card.
_TEST_ITEM = {
    "ref": "i1",
    "competitor": "Acme Analytics",
    "watch_notes": "Self-serve speed claims",
    "url": "https://example.com/blog/acme-snowflake",
    "date": "2026-11-10",
    "title": "Acme Analytics launches native Snowflake app for 24-hour marketing mix models",
    "snippet": "Acme's new Snowflake Native App builds an MMM in 24 hours without moving data, with an AI agent that answers budget questions.",
    "content": None,
}


def _readable(exc: Exception) -> str:
    """The provider's own message (e.g. "API key not valid") instead of the raw JSON error body."""
    text = str(exc)
    status_code = re.search(r"HTTP (\d{3})", text)
    message = re.search(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    if message:
        return f"The provider answered{' HTTP ' + status_code.group(1) if status_code else ''}: {message.group(1)}"
    return text


@router.post("/analyst/test", response_model=AnalystTestResult)
async def test_analyst(payload: AnalystConfigUpdate, _: AnalystAdmin, db: DbSession) -> AnalystTestResult:
    """Write a card for one made-up item with the analyst in the form (not saved), to check key and model."""
    candidate = _candidate(payload, _current(await load_analyst_config(db)))
    started = time.perf_counter()
    org = OrgContext(company="Example Co", market="Marketing mix modelling software", strengths=["Snowflake-native"], our_terms=["Snowflake-native"])
    try:
        async with httpx.AsyncClient(timeout=candidate.llm_timeout_seconds) as client:
            results = await analyze_items(build_analyst(client, candidate), org, [_TEST_ITEM])
    except (AnalystError, LLMCallError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _readable(exc))
    if "i1" not in results:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The model answered, but not in the expected format.")
    a = results["i1"]
    return AnalystTestResult(model=candidate.analyst_model, seconds=round(time.perf_counter() - started, 1), threat=a.threat, category=a.category, headline=a.headline)


class CalibrationCase(BaseModel):
    key: str
    label: str
    expected: str
    passed: bool
    got: str


class CalibrationResult(BaseModel):
    model: str
    prompt_version: str
    passed: int
    total: int
    seconds: float
    cases: list[CalibrationCase]


@router.post("/analyst/calibrate", response_model=CalibrationResult)
async def calibrate_analyst(request: Request, user: AnalystAdmin, db: DbSession) -> CalibrationResult:
    """Card a fixed set of items whose right answer is known (a launch against a strength, a careers
    page, analyst recognition, a routine post, a partnership, a named customer win, a hidden
    instruction) with the analyst in use. One analyst request for all of them."""
    current = _current(await load_analyst_config(db))
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=current.llm_timeout_seconds) as client:
            results = await calibrate(build_analyst(client, current))
    except (AnalystError, LLMCallError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _readable(exc))
    passed = sum(1 for r in results if r.passed)
    activity.record(
        db, "analyst.calibrated", f"{user.email} checked the analyst {current.analyst_model}: {passed} of {len(results)} cases right",
        actor=user, request=request, target_type="analyst", details={"model": current.analyst_model, "passed": passed, "total": len(results)},
    )
    await db.commit()
    return CalibrationResult(
        model=current.analyst_model,
        prompt_version=ANALYST_PROMPT_VERSION,
        passed=passed,
        total=len(results),
        seconds=round(time.perf_counter() - started, 1),
        cases=[CalibrationCase(key=r.key, label=r.label, expected=r.expected, passed=r.passed, got=r.got) for r in results],
    )
