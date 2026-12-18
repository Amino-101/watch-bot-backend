from functools import lru_cache
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "WatchBot Competitive Intelligence API"
    # dev | prod. prod refuses to start without a valid ENCRYPTION_KEY, forces secure cookies and hides /docs.
    environment: Literal["dev", "prod"] = "dev"
    # SQLite for a single machine (the default); postgresql+asyncpg://user:pass@host:5432/db for anything shared.
    database_url: str = "sqlite+aiosqlite:///./watchbot.db"
    sql_echo: bool = False
    # Connection pool, used for Postgres only (SQLite has no server to pool connections to).
    db_pool_size: int = 10
    db_max_overflow: int = 20
    # Browser origins allowed to call the API with the session cookie (also checked against CSRF).
    cors_origins: list[str] = ["http://localhost:4210"]
    # text (readable) or json (one object per line, for log collectors).
    log_format: Literal["text", "json"] = "text"
    log_level: str = "INFO"

    # Sign-in sessions: an opaque token in an httpOnly cookie, stored hashed server-side.
    session_cookie_name: str = "watchbot_session"
    # Set true whenever the app is served over HTTPS (the cookie is then never sent in clear text).
    cookie_secure: bool = False
    # Signed out after this long without activity, and in any case this long after signing in.
    session_idle_minutes: int = 8 * 60
    session_absolute_hours: int = 7 * 24
    # Account lockout after repeated wrong passwords.
    login_max_failures: int = 5
    login_lockout_minutes: int = 15
    password_min_length: int = 10

    # Fernet key used to encrypt LLM API keys at rest.
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    encryption_key: str = ""

    # Analyst LLM (writes a card for every item and the brief around them). The AI connection page overrides these.
    analyst_provider: Literal["anthropic", "openai", "google"] = "google"
    analyst_model: str = "gemini-3.5-flash"
    analyst_api_key: str = ""
    analyst_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # Free API tiers allow a handful of requests a minute: keep this low.
    analyst_concurrency: int = 2
    # Items sent to the analyst in one request; batching keeps free-tier quotas usable.
    analyst_batch_size: int = 6
    # Briefs over many items take a while, especially with thinking models.
    llm_timeout_seconds: float = 180.0

    # Scraper
    fetch_timeout_seconds: float = 25.0
    fetch_concurrency: int = 4
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0 Safari/537.36 WatchBot/0.1"
    )
    # Newest entries kept per source per scan; older archive pages are ignored.
    max_items_per_source: int = 150
    # Guard against one run sending a whole archive to the analyst (and the bill that comes with it).
    analyze_max_items_per_run: int = 150
    # Optional: raises GitHub's limit from 60 to 5000 requests an hour for github.com sources.
    github_token: str = ""
    # Outbound fetches (sources, article pages) to private, loopback or link-local addresses are refused,
    # so a source URL or a link in scraped text can't reach internal services. Tests turn this off.
    allow_private_urls: bool = False

    # Run queue. The API process runs a worker loop by default (one process for local use);
    # set RUN_WORKER_IN_API=false and start `python -m app.worker` processes to scale out.
    run_worker_in_api: bool = True
    worker_poll_seconds: float = 2.0
    # A running analysis renews its lease every third of this; an expired lease means its worker died.
    worker_lease_seconds: int = 90

    @model_validator(mode="after")
    def _production_defaults(self) -> "Settings":
        # Session cookies only ever travel over HTTPS in production.
        if self.environment == "prod":
            self.cookie_secure = True
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


def check_config(s: Settings) -> list[str]:
    """Raise at startup, not on the first request, when the configuration can't work.
    Returns warnings about things that work but are limited."""
    from cryptography.fernet import Fernet

    warnings = []
    if s.encryption_key:
        try:
            Fernet(s.encryption_key.encode())
        except ValueError as exc:
            raise RuntimeError("ENCRYPTION_KEY is not a valid Fernet key (see .env.example for how to make one)") from exc
    elif s.environment == "prod":
        raise RuntimeError("ENCRYPTION_KEY is required in production")
    else:
        warnings.append("ENCRYPTION_KEY is not set: AI keys can't be saved from the app until it is")
    if s.environment == "prod" and s.allow_private_urls:
        raise RuntimeError("ALLOW_PRIVATE_URLS must stay off in production")
    return warnings
