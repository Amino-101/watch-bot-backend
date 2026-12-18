# WatchBot: competitive intelligence briefs

**Your competitors' moves, turned into a weekly brief your team can act on.**

Tell WatchBot who you are and who you compete with. It reads their blogs, newsrooms, changelogs and sitemaps, has an AI sort signal from noise, and writes a brief in the same shape every time: what changed, how it compares to you, and what product, sales, marketing and leadership should do about it.

![Python](https://img.shields.io/badge/Python_3.11-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy_2-D71F00?logo=sqlalchemy&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![Angular](https://img.shields.io/badge/Angular_19-DD0031?logo=angular&logoColor=white)
![Tailwind CSS](https://img.shields.io/badge/Tailwind_CSS_4-06B6D4?logo=tailwindcss&logoColor=white)

## Features

- **Source monitoring**: RSS, sitemaps and HTML pages, auto detected, with include patterns and a safe URL guard
- **AI analysis** that classifies each item as GAP, PARITY, WINS or WATCH against your own offering
- **Consistent briefs**: market snapshot, threat counts, news matrix, deep dives and recommendations, for any week, month, quarter, year or custom dates
- **Scheduled briefs and change tracking** between runs
- **AI assisted import**: describe your market and let an assistant draft your competitor list and sources
- **Teams**: organizations, roles, activity log, same security model as RankBot
- **Tested**: 89 tests, ruff and mypy in CI

Try it instantly: a fresh install loads a demo company (Northwind Tasks, fictional) with four real competitors and their public sources.

| Part | Repo | Stack |
|---|---|---|
| Backend (this repo) | [watch-bot-backend](https://github.com/Amino-101/watch-bot-backend) | FastAPI, async SQLAlchemy 2, Pydantic v2, httpx, feedparser, BeautifulSoup, Alembic, SQLite or PostgreSQL |
| Frontend | [watch-bot-frontend](https://github.com/Amino-101/watch-bot-frontend) | Angular 19 (standalone components, signals), Tailwind CSS v4, PrimeIcons |

Clone both side by side, e.g. `WatchBot/backend` and `WatchBot/frontend`; the commands below assume that layout. `examples/starter.json` holds the demo organization: a fictional company and four competitors with their sources.

Ports: API **8010**, UI **4210**. RankBot keeps 8000/4200.

## Run it locally

**Backend** (Python 3.11+)

```bash
cd backend
py -3.11 -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt
cp .env.example .env          # then fill ENCRYPTION_KEY (command in the file)
.venv/Scripts/alembic upgrade head
.venv/Scripts/uvicorn app.main:app --reload --port 8010
```

API docs: http://localhost:8010/docs

**Frontend**

```bash
cd frontend
npm install
npm start                     # http://localhost:4210, proxies /api to :8010
```

**First run:**
1. Open the app: it asks you to create the **admin account** (first run only). Existing organizations become yours. Add colleagues on **Settings → Users** (they get a temporary password and choose their own at first sign-in), then give them access to an organization under **Company profile → People**. Locked out? `python -m app.cli reset-password --email you@company.com` (or `create-admin`).
2. A fresh install already has the **Northwind Tasks** demo organization. To add your own, use **+ New** in the sidebar. You can start from the demo example.
3. On **Settings → AI connection** (admins change it; everyone can see it), choose the AI (a Google AI Studio key with `gemini-3.5-flash` works) and click **Test**. Web search needs a provider and key with search; free Gemini keys have no Google Search quota.
4. On **Run analysis**, pick a period, then click **Run analysis**. The brief opens in **Briefs** when it is ready.

**Checks** (CI runs the same on every push):

| | |
|---|---|
| Backend tests | `cd backend && .venv/Scripts/python -m pytest` (SQLite, mocked HTTP, a fake analyst; no keys needed). `TEST_DATABASE_URL=postgresql+asyncpg://…` runs them on Postgres. |
| Backend lint and types | `.venv/Scripts/ruff check app tests` and `.venv/Scripts/python -m mypy app` |
| Frontend | `npm run lint`, `npm run build` |

**Docker** (the whole stack on Postgres, with a separate worker): `cd backend && docker compose up --build`, then http://localhost:8080. `docker compose up db` starts only Postgres.

## Security and scaling

Shared with RankBot; see `ARCHITECTURE.md` for the full standard.

- **Sign-in.** Email and password, hashed with Argon2id (accounts from before keep their scrypt hash until their next sign-in, which re-hashes it). A session is an httpOnly, SameSite=Lax cookie; only a SHA-256 of its token is stored, with an idle timeout and an absolute lifetime. Five wrong passwords lock the account for 15 minutes (stored in the database, so it holds across API replicas); an admin can unlock it. Changing or resetting a password, or deactivating a user, signs out their other sessions.
- **Roles** (`app/auth/permissions.py`). Routes ask for a permission, never a role, and every route declares one (a test checks it).
  - **Admin**: everything, including users, the AI connection and the activity log, in every organization.
  - **Marketing**: sets up organizations, competitors and sources, runs analyses, reads briefs.
  - **Executive**: reads briefs.
- **Organizations.** A user sees an organization only as a member; admins see all. **Owners** (and admins) manage its people and can delete it; there is always at least one owner, and at least one active admin.
- **Isolation.** Every route checks access to the organization a row belongs to (`app/auth/deps.py`). Rows of other organizations answer 404, so their ids aren't confirmed.
- **CSRF.** Writes need the `X-Requested-With` header (the app sends it) and, when a browser sends an Origin, one in `CORS_ORIGINS`; on top of the SameSite cookie.
- **Activity log.** Sign-ins, user, AI-connection, organization and member changes, and runs started are recorded (never secrets); admins read it under **Settings → Activity**.
- **Outbound requests.** Sources, article pages and links from the AI's web search can only reach public http(s) addresses (`app/scraper/safety.py`). Each redirect is checked too, so loopback, private networks and cloud metadata (169.254.169.254) are refused. Sitemaps are parsed with defusedxml.
- **Headers and logs.** Every response carries `X-Request-ID` and security headers. Logs are one line per event (`LOG_FORMAT=json` for collectors) and include the request id. `/health` is liveness and `/ready` checks the database.
- **Runs are a queue.** A run is stored `pending` and a worker claims it with one conditional update, so no run is taken twice. While it works it renews a lease; a run whose lease expired belonged to a worker that died and is marked failed. Pending runs survive restarts. A partial unique index allows one active run per organization, even under concurrent requests.
  - The API runs a worker by default.
  - To scale out, set `RUN_WORKER_IN_API=false` and start any number of `python -m app.worker` processes; the API can then run as several replicas.
- **Production settings.** `ENVIRONMENT=prod` requires a valid `ENCRYPTION_KEY`, uses secure cookies and hides `/docs`. The Docker images run as non-root users.

## How a run works

```
sources ──read──▶ items (one per URL per organization) ──AI──▶ a card per item ──┐
web search (competitors + market) ──▶ items ──────────────────────────────────────┤
                                                                                  ▼
                      cards filtered by period, competitors, categories, threat (in code)
                                                                                  ▼
                      AI writes snapshot, key figures, deep dives, recommendations
```

1. **Read sources.** New items are stored once per organization by normalised URL. Everything a source lists on its first read is its archive. Archive items count in a period only when their date is real (from the feed or the page).
2. **Search the web** (optional). The AI searches for each competitor's news in the period, and for the market as a whole (analyst reports, studies, acquisitions). Only results with a real URL are kept, and an answer given without searching is ignored.
3. **Analyse.** Every item in the period without a card gets one (`app/analyst/contract.py` `ItemAnalysis`): headline, date, category (product, strategy, partnership, analyst, methodology, customer, event), threat 1–5, the claim, our equivalent, verdicts, matched themes, customers named, a sales line. At most `ANALYZE_MAX_ITEMS_PER_RUN` (150) per run, newest first; run again to include the rest.
4. **Write the brief.** The news matrix and the threat counts are built in code from the cards, so every brief has the same shape. The AI (`BriefSynthesis`) writes only what goes around them, and code checks it:
   - A key figure without a real card behind it is dropped.
   - Cards the AI says report the same news are merged.
   - Empty teams are dropped from the recommendations.

**Standing items.** High-threat news (4–5) from the year before the period is carried into the brief and labelled *standing*, up to 8. Turn it off in the run options.

**Organization profile.** Everything the brief says about "us" comes from it:
- **What you sell** and **what makes you different** feed "our equivalent" and the verdicts.
- **Who you sell to** and **themes to track** feed the tags and the deep dives.
- **Answers your sales team already uses** feed the sales recommendations.
- **Market** drives the market web search and the brief title.

**Exports.** Every brief opens as a standalone HTML page (`/api/v1/runs/{id}/html`, add `?download=true` to save it) or copies as Markdown.

**Analyst.** `app/analyst/`: `contract.py` (fields and vocabularies; a test keeps schemas and validators in sync), `prompt.py` (instructions; bump `ANALYST_PROMPT_VERSION` on every change, and items are re-analysed when their version is older), `backends.py` (Claude, OpenAI or Gemini), `engine.py`.

## API

| Method | Path | Notes |
|---|---|---|
| GET/POST, GET/PATCH/DELETE | `/api/v1/orgs`, `/api/v1/orgs/{id}` | The organization profile, with counts. |
| POST, GET | `/api/v1/orgs/{id}/import`, `/api/v1/orgs/{id}/export` | Competitors (matched by name), sources (deduplicated by URL), optionally the profile. All or nothing; `dry_run` counts without saving. |
| GET | `/api/v1/import/starter` | The bundled demo organization. |
| GET/POST | `/api/v1/orgs/{id}/competitors` | With sources and stats. |
| GET/PATCH/DELETE | `/api/v1/competitors/{id}` | |
| POST, PATCH/DELETE | `/api/v1/competitors/{id}/sources`, `/api/v1/sources/{id}` | |
| POST | `/api/v1/sources/test` | Reads a source without saving; returns the resolved method and the first 15 items. |
| POST | `/api/v1/orgs/{id}/runs` | `{preset, period_key?, start?, end?, competitor_ids?, categories?, min_threat, include_standing, refresh_sources, web_search}`. `202`; runs in the background; one at a time per organization (`409`). |
| GET | `/api/v1/orgs/{id}/runs`, `/api/v1/orgs/{id}/periods?preset=` | History; the weeks/months/quarters/years to choose from. |
| GET/DELETE | `/api/v1/runs/{id}` | Poll for progress; `content` is the brief. |
| GET | `/api/v1/runs/{id}/html`, `/api/v1/runs/{id}/markdown` | Exports. |
| GET/PUT/DELETE, POST | `/api/v1/analyst`, `/api/v1/analyst/test` | The AI connection (app-wide; read: `analyst:read`, change: `analyst:write`); the key is Fernet-encrypted. |
| GET, POST | `/api/v1/auth/setup-status`, `/api/v1/auth/setup`, `/api/v1/auth/login`, `/api/v1/auth/logout` | Public. `setup` creates the first admin and works only while there are no users. |
| GET, POST | `/api/v1/auth/me`, `/api/v1/auth/change-password` | The signed-in user with `role`, `permissions`, `must_change_password`. |
| GET | `/api/v1/roles` | `users:manage`. |
| GET/POST, PATCH | `/api/v1/users`, `/api/v1/users/{id}` | `users:manage`; creating returns the temporary password once. |
| POST | `/api/v1/users/{id}/reset-password`, `/api/v1/users/{id}/unlock` | `users:manage`. |
| GET | `/api/v1/activity` | `activity:read`, paged. |
| GET/POST, PATCH/DELETE | `/api/v1/orgs/{id}/members`, `/api/v1/orgs/{id}/members/{user_id}` | Who may work on an organization; changes by owners and admins. |

## Known limitations

- **DNS rebinding.** The outbound check resolves a host before the request; a host that answers differently a moment later isn't caught. Pinning connections to the checked address would close it.
- **Nothing runs on a schedule.** Briefs are written when you run them; refresh sources regularly (any run does) so first-seen dates stay meaningful for sites without real dates.
- **SQLite locally, Postgres for shared use.** The migrations and the test suite run on both (checked on SQLite and on a local Postgres 16; the CI workflow does the same on every push). Migration 0002 cannot be undone; restore a backup instead.
- **Sites change.** HTML listings depend on page structure. When a source starts failing, the run log and the competitor page say so; switch it to the site's feed or sitemap with a pattern.
- **Not yet verified against a live LLM.** The requests use the same shapes as RankBot's judge, which were verified live for Gemini. Run **AI connection → Test** first.
