import os
import re
from typing import Any

from cryptography.fernet import Fernet

# Must be set before app modules read settings.
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./test_watchbot.db")
os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("ANALYST_API_KEY", "test-analyst-key")
# Tests drive the queue themselves (process_pending) and mock HTTP, so no DNS-based URL guard.
os.environ["RUN_WORKER_IN_API"] = "false"
os.environ["ALLOW_PRIVATE_URLS"] = "true"
# Set TEST_DATABASE_URL=postgresql+asyncpg://... to run the suite against Postgres (CI does).
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker  # noqa: E402

from app.core.database import Base, build_engine, get_db, get_sessionmaker  # noqa: E402
from app.main import app  # noqa: E402
from app.providers import LLMAnswer  # noqa: E402

ADMIN = {"email": "admin@example.com", "full_name": "Ada Admin", "password": "Correct-horse-battery-9"}
OTHER_PASSWORD = "Another-good-passw0rd"
# What the web app sends on every request (the CSRF check requires it on writes).
HEADERS = {"X-Requested-With": "WatchBot"}


def new_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=HEADERS)


class FakeAnalyst:
    """Stands in for the LLM. Items whose title says 'Snowflake' are critical product launches;
    'careers' pages are not relevant; everything else is a low-threat strategy item."""

    model = "fake-model"
    provider = "google"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.search_answer = "[]"
        self.searches: list[str] = []
        self.merge: list[str] = []
        self.claim = "They launched it."
        # Set to make every card request fail as a used-up quota would.
        self.refuse_items = False
        # Refuse after this many successful card requests (a quota running out mid-run).
        self.refuse_after: int | None = None
        # Threat to give an item by its exact title (overrides the Snowflake rule), and what the brief call was sent.
        self.threat_by_title: dict[str, int] = {}
        self.brief_inputs: list[str] = []

    async def json(self, system: str, user: str, schema: dict[str, Any], name: str) -> dict[str, Any]:
        self.calls.append(name)
        if name == "item_analyses":
            if self.refuse_after is not None and self.calls.count("item_analyses") > self.refuse_after:
                self.refuse_items = True
            if self.refuse_items:
                from app.analyst import AnalystAccountError

                raise AnalystAccountError("HTTP 429: exceeded your current quota")
            items = []
            for ref, title in re.findall(r'<item ref="(i\d+)">.*?title: (.*?)\n', user, re.S):
                hot = "snowflake" in title.lower()
                items.append(
                    {
                        "ref": ref,
                        "relevant": "careers" not in title.lower(),
                        "headline": f"Headline: {title}",
                        "date_label": "",
                        "category": "product" if hot else "not-a-category",
                        "threat": self.threat_by_title.get(title, 9 if hot else 2),  # 9 checks clamping to 5
                        "claim": self.claim,
                        "our_equivalent": "Our Snowflake app" if hot else "",
                        "deltas": [{"verdict": "gap", "text": "Faster setup."}, {"verdict": "win", "text": "White-box."}] if hot else [{"verdict": "watch", "text": "Minor."}],
                        "themes": ["snowflake integrations", "made-up theme"] if hot else [],
                        "customers_named": [],
                        "sales_line": "Ask them who owns the model." if hot else "",
                    }
                )
            return {"items": items}
        self.brief_inputs.append(user)
        refs = re.findall(r'<card ref="(c\d+)">', user)
        return {
            "snapshot": "Two moves matter this month.",
            "key_figures": [{"value": "24h", "label": "Acme setup time", "ref": refs[0] if refs else "c1"}, {"value": "99%", "label": "Made up", "ref": "c99"}],
            "merges": [{"refs": self.merge, "headline": "Merged headline"}] if self.merge else [],
            "deep_dives": [
                {"title": "Speed", "them_label": "Acme", "them": "24h", "us_label": "Us", "us": "Weeks", "verdict": "gap", "verdict_text": "Cut setup time.", "refs": refs[:1]}
            ],
            "recommendations": [
                {"team": "leadership", "items": [{"priority": "medium", "lead": "", "text": "Decide."}]},
                {"team": "product", "items": [{"priority": "high", "lead": "", "text": "Build it."}]},
                {"team": "marketing", "items": []},
            ],
            "watch_next": ["Acme's next release"],
        }

    async def search(self, prompt: str) -> LLMAnswer:
        self.searches.append(prompt)
        return LLMAnswer(self.search_answer, searched=True, sources=1)


@pytest.fixture
def fake_analyst(monkeypatch) -> FakeAnalyst:
    fake = FakeAnalyst()
    builder = lambda client, settings=None: fake  # noqa: E731
    for module in ("app.services.analysis",):
        monkeypatch.setattr(f"{module}.build_analyst", builder)
    return fake


@pytest_asyncio.fixture
async def maker(tmp_path):
    engine = build_engine(url=TEST_DATABASE_URL or f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _override(maker) -> None:
    async def _get_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_sessionmaker] = lambda: maker


@pytest_asyncio.fixture
async def anon(maker):
    """A browser that hasn't signed in. `anon.maker` is the test database."""
    _override(maker)
    async with new_client() as ac:
        ac.maker = maker  # type: ignore[attr-defined]
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(anon):
    """Signed in as the first admin (created through first-run setup)."""
    resp = await anon.post("/api/v1/auth/setup", json=ADMIN)
    assert resp.status_code == 201, resp.text
    return anon


async def sign_in_as(maker, email: str, *, role: str = "marketing") -> AsyncClient:
    """Another browser, signed in as a new user with `role`. Close it with `await c.aclose()`."""
    from app.auth.passwords import hash_password
    from app.models import User

    async with maker() as db:
        db.add(User(email=email, full_name=email.split("@")[0].title(), role=role, password_hash=hash_password(OTHER_PASSWORD)))
        await db.commit()
    c = new_client()
    resp = await c.post("/api/v1/auth/login", json={"email": email, "password": OTHER_PASSWORD})
    assert resp.status_code == 200, resp.text
    return c
