"""The analyst (AI connection page, else ANALYST_* from .env), and the organization as the analyst sees it."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.analyst import AnalystError, OrgContext
from app.core.config import Settings, get_settings
from app.core.security import EncryptionError, decrypt_secret
from app.models import SINGLETON_ID, AnalystConfig, Organization


async def load_analyst_config(db: AsyncSession) -> AnalystConfig | None:
    return await db.get(AnalystConfig, SINGLETON_ID)


def apply_analyst_config(config: AnalystConfig | None, base: Settings | None = None) -> Settings:
    """Settings with the saved analyst laid over .env."""
    base = base or get_settings()
    if config is None:
        return base
    try:
        key = decrypt_secret(config.api_key_encrypted)
    except EncryptionError as exc:
        raise AnalystError(f"The saved analyst key cannot be read: {exc}") from exc
    return base.model_copy(
        update={
            "analyst_provider": config.provider,
            "analyst_model": config.model,
            "analyst_api_key": key,
            "analyst_effort": config.effort,
        }
    )


async def effective_analyst_settings(db: AsyncSession) -> Settings:
    return apply_analyst_config(await load_analyst_config(db))


def org_context(o: Organization) -> OrgContext:
    return OrgContext(
        company=o.company,
        market=o.market or "",
        offering=o.offering or "",
        strengths=list(o.strengths or []),
        segments=list(o.segments or []),
        themes=list(o.themes or []),
        our_terms=list(o.our_terms or []),
        playbook=list(o.playbook or []),
    )
