"""Request dependencies for the app's own routes: the database and the analyst.
Who is signed in and what they may access lives in app.auth.deps."""

from typing import Annotated

from fastapi import Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analyst import AnalystError
from app.core.config import Settings
from app.core.database import get_db, get_sessionmaker
from app.services.app_settings import effective_analyst_settings

DbSession = Annotated[AsyncSession, Depends(get_db)]
SessionMaker = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]


async def get_analyst_settings(db: DbSession) -> Settings:
    """The analyst saved on the AI connection page, else the ANALYST_* values from .env."""
    try:
        return await effective_analyst_settings(db)
    except AnalystError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))


AnalystSettings = Annotated[Settings, Depends(get_analyst_settings)]
