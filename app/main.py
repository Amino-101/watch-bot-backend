import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api.v1 import auth, competitors, meta, orgs, runs, users
from app.auth.deps import current_user
from app.core.config import check_config, get_settings
from app.core.database import get_sessionmaker
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware
from app.services.watchlist import seed_if_empty
from app.services.worker import worker_loop

settings = get_settings()
configure_logging(settings.log_format, settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    for warning in check_config(settings):
        logger.warning(warning)
    try:
        await seed_if_empty(get_sessionmaker())
    except Exception:
        logger.exception("Could not seed the starter organization")
    stop = asyncio.Event()
    worker = asyncio.create_task(worker_loop(get_sessionmaker(), stop)) if settings.run_worker_in_api else None
    yield
    if worker:
        stop.set()
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker


app = FastAPI(title=settings.app_name, version="0.3.0", lifespan=lifespan, docs_url="/docs" if settings.environment == "dev" else None, redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-Requested-With", "X-Request-ID"],
)
app.add_middleware(RequestContextMiddleware)

# Signing in is the only thing reachable without a session.
public_v1 = APIRouter(prefix="/api/v1")
public_v1.include_router(auth.public_router)
app.include_router(public_v1)

# Everything else requires a signed-in user (deny by default); routes then check permissions.
api_v1 = APIRouter(prefix="/api/v1", dependencies=[Depends(current_user)])
for module in (auth, users, orgs, competitors, runs, meta):
    api_v1.include_router(module.router)
app.include_router(api_v1)


@app.get("/health", tags=["health"])
async def health() -> dict[str, str]:
    """Liveness: the process answers."""
    return {"status": "ok"}


@app.get("/ready", tags=["health"])
async def ready() -> JSONResponse:
    """Readiness: the database answers too."""
    try:
        async with get_sessionmaker()() as db:
            await db.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Readiness check failed")
        return JSONResponse({"status": "unavailable", "database": "down"}, status_code=503)
    return JSONResponse({"status": "ok", "database": "up"})
