# RankBot and WatchBot: shared architecture

RankBot and WatchBot follow this standard in every repo (`*-backend`, `*-frontend`). A change to
the standard is made here first, then in both apps. App-specific parts (the domain: audits/prompts
vs competitors/briefs) live in their own modules and never change the shared ones.

## Stack

| | |
|---|---|
| Backend | Python 3.11, FastAPI, async SQLAlchemy 2, Alembic, Pydantic v2 / pydantic-settings, httpx |
| Database | SQLite (aiosqlite) for local use, Postgres 16 (asyncpg) for shared use; every migration runs on both |
| Frontend | Angular 19 standalone components and signals, Tailwind CSS v4, PrimeIcons |
| Checks | ruff and mypy (backend), angular-eslint and prettier config (frontend), pytest on SQLite and Postgres |
| Delivery | One Dockerfile per repo (API image doubles as the worker), docker-compose (db, api, worker, web), GitHub Actions |

## Backend layout

```
app/
  main.py          app factory: middleware, public router (/auth sign-in), protected router
                   (dependencies=[Depends(current_user)], deny by default), /health, /ready, lifespan
                   (config checks, optional in-process worker)
  cli.py           python -m app.cli create-admin | reset-password | copy-db
  worker.py        python -m app.worker (standalone job worker)
  auth/            WHO you are and WHAT you may do. The only place that decides access.
    passwords.py     argon2id (argon2-cffi); verify returns (ok, needs_rehash); hashing runs in a thread
    sessions.py      opaque token in an httpOnly SameSite=Lax cookie, SHA-256 stored; idle + absolute expiry; revocation
    permissions.py   Role (admin | marketing | executive) -> Permission matrix ("area:action")
    deps.py          csrf_protect (X-Requested-With header + Origin), current_user, require(*permissions),
                     organization access (OrgAccess, org_access, ensure_org_access, OrgMember, OrgManager)
    activity.py      record(...) appends an ActivityEvent in the caller's transaction
  core/
    config.py        Settings (names below); check_config() fails fast on bad configuration
    database.py      engine (pool settings for Postgres; FK + WAL pragmas for SQLite), get_db, get_sessionmaker
    security.py      Fernet encryption of stored API keys
    time.py          utcnow(), as_utc()
    logging.py       configure_logging(text|json); request id on every line
    middleware.py    request id + access log, security headers (+ Cache-Control: no-store on /api)
  api/deps.py      DbSession, SessionMaker, app-specific settings dependencies
  api/v1/          auth.py, users.py, orgs.py (+ members), then the app's own routers
  models/          user.py (User, UserSession, ActivityEvent, Membership), organization.py, the app's models,
                   and one job model that is also the queue (see Jobs)
  schemas/         Pydantic request/response models, one module per area (auth.py, organization.py, ...)
  services/        business logic; services/worker.py is the queue worker
  providers/       LLM provider adapters (anthropic, openai_compatible, google, registry) - identical in both apps
```

## Access control

- **Roles** (app-wide, `users.role`): `admin` (everything, sees every organization), `marketing` (does the
  work), `executive` (reads results). Routes ask for **permissions**, never roles: `require(Permission.X)`.
  The permission names follow `area:action`; each app lists its own in `auth/permissions.py`.
  Shared names: `orgs:read`, `orgs:write`, `results:read`, `users:manage`, `activity:read`.
- **Organizations** (`memberships`): a user sees an organization only as a member (`owner` | `member`);
  admins see all. The creator of an organization becomes its owner. Owners and admins manage members and
  may delete it; there is always at least one owner. Rows reached by their own id (a competitor, a run,
  a prompt) are checked against their organization; no access answers **404**, not 403.
- **Accounts**: argon2id; minimum 10 characters; per-account lockout in the database (`failed_logins`,
  `locked_until`); admins create users with a temporary password (`must_change_password`), reset and
  unlock them; there is always one active admin; password changes and deactivation revoke other sessions.
- **Sessions**: idle timeout (`SESSION_IDLE_MINUTES`) and absolute lifetime (`SESSION_ABSOLUTE_HOURS`).
- **CSRF**: writes need the `X-Requested-With` header (the frontend adds it) and, when sent, an allowed Origin.
- **Activity log**: sign-ins, user and role changes, AI-setup changes, organization and member changes,
  job starts. Never secrets.

### Auth API (identical in both apps)

| Method | Path | Notes |
|---|---|---|
| GET | `/api/v1/auth/setup-status` | public; `{needs_setup}` |
| POST | `/api/v1/auth/setup` | public; first admin only |
| POST | `/api/v1/auth/login`, `/api/v1/auth/logout` | public |
| GET | `/api/v1/auth/me` | `MeRead` with `role`, `role_label`, `permissions`, `must_change_password` |
| POST | `/api/v1/auth/change-password` | |
| GET | `/api/v1/roles` | `users:manage` |
| GET/POST, PATCH | `/api/v1/users`, `/api/v1/users/{id}` | `users:manage`; create returns the temporary password once |
| POST | `/api/v1/users/{id}/reset-password`, `/api/v1/users/{id}/unlock` | `users:manage` |
| GET | `/api/v1/activity` | `activity:read`, paged |
| GET/POST, PATCH/DELETE | `/api/v1/orgs/{id}/members`, `/api/v1/orgs/{id}/members/{user_id}` | read: members; change: owners and admins |

`GET /api/v1/orgs` returns `my_role` (`owner` | `member` | null for an admin who isn't a member).

## Jobs (audits, analysis runs)

The job table **is** the queue; no broker. A job is created `pending`; a worker claims it with one
conditional `UPDATE ... WHERE status = 'pending'` (never taken twice, SQLite or Postgres), stores
`worker_id` and `lease_expires_at`, and renews the lease while it works. A `running` job with an expired
lease is marked failed (`expire_stale`). Pending jobs survive restarts. A partial unique index allows one
active (`pending`/`running`) job per organization. The API runs a worker loop by default
(`RUN_WORKER_IN_API=true`); to scale out, turn it off and start `python -m app.worker` processes.
Tests drain the queue with `process_pending(sessionmaker)`.

Job lifecycle (same in both apps):
- **Start now.** When `RUN_WORKER_IN_API` is on, the start endpoint claims and runs the job it just queued
  (`start_now`), so it never waits for the next poll; whichever claim wins runs it.
- **Ownership.** A job writes results only while it still owns the row (`status = 'running'` and its
  `worker_id`). A lease renewal that finds the row no longer ours cancels the running task.
- **Cancel.** `POST .../{id}/cancel` moves a pending or running job to `cancelled` (work already done is kept);
  409 once it has finished.
- **Run again.** `POST .../{id}/rerun` queues a new job from the stored request (filters, period, options).
- Every start, cancel and rerun is recorded in the activity log.
- **Schedules.** An organization may ask for a job on a schedule (WatchBot: weekly or monthly briefs).
  The worker loop checks about once a minute and queues only the latest finished period, under a
  `schedule_key` that is unique per organization, so several workers queue it once and missed periods
  are never back-filled. Nothing is queued while the AI isn't connected; the settings page says so.

## Data entry

Lists of things to watch (competitors and sources, prompts, a company profile) can be filled by an AI
assistant: `GET /import/schema` serves the JSON schema generated from the import model, and
`GET /orgs/{id}/import/prompt` a ready prompt (schema, example, what we already have, "JSON only").
The user pastes the answer back; a dry run (`dry_run: true`) returns a per-row plan and field errors
before anything is saved. Imports are all or nothing.

## AI calls

- Text from the web or from users is **data**: it goes inside tags (`<item>`, `<answer>`, ...) and every
  `<tag` or `</tag` inside it is escaped first (`&lt;`), so it can't close the block and pose as instructions.
- Each AI role has a **calibration check**: a handful of canned cases with known answers
  (`POST .../calibrate`), shown on the settings page as "Check the analyst/judge".
- A refused account (bad key, no credit) stops the job's remaining calls with a clear error; a quota that
  runs out mid-job keeps what was done and says so.

## Configuration (same names in both apps)

`ENVIRONMENT` (dev|prod), `DATABASE_URL` (default SQLite), `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `SQL_ECHO`,
`CORS_ORIGINS`, `LOG_FORMAT` (text|json), `LOG_LEVEL`, `ENCRYPTION_KEY`, `SESSION_COOKIE_NAME`,
`COOKIE_SECURE`, `SESSION_IDLE_MINUTES`, `SESSION_ABSOLUTE_HOURS`, `LOGIN_MAX_FAILURES`,
`LOGIN_LOCKOUT_MINUTES`, `PASSWORD_MIN_LENGTH`, `RUN_WORKER_IN_API`, `WORKER_POLL_SECONDS`,
`WORKER_LEASE_SECONDS`, `LLM_TIMEOUT_SECONDS`, plus each app's own (judge/analyst, scraper).
`ENVIRONMENT=prod` requires a valid `ENCRYPTION_KEY`, forces secure cookies and hides `/docs`.

## Frontend layout

```
src/app/
  app.component.ts   app.config.ts (HTTP interceptor: X-Requested-With, 401 -> sign-in, 403 password change)
  app.routes.ts      public routes (login, setup); everything else under the shell, guarded
  pages/             routed screens only
    auth/              login, setup, account, change-password
    admin/             users, activity (and the settings tabs)
    ...                the app's screens
  components/        reusable pieces: shell, sidebar, modal, select, switch, toasts, org-members,
                     auth/ (auth-card, password-field, change-password-form), the app's widgets
  services/          api.service.ts, auth.service.ts (user, permissions, can()), auth.guards.ts,
                     org-context, catalog, toast, confirm, ui-state, the app's state services
  models/api.models.ts   mirrors the backend schemas
  content/           labels and help text
  ui/                plain helpers, no components: format.ts (dates, numbers), pipes.ts, status.ts
                     (job status labels and tones), download.ts (file saves)
```

- A screen bigger than ~400 lines becomes a **feature folder**: `pages/<feature>/` with the routed
  component, its sub-components, a `<feature>.utils.ts` for pure logic and, when several pieces share state,
  a `<feature>-store.service.ts` (signals).
- Shared widgets are identical in both apps: shell and sidebar (mobile drawer below `lg`), page-header,
  select (keyboard navigation, combobox ARIA), segmented, switch, modal, toasts, paginator, logo,
  provider-logo, org-members, confirm-dialog, help-banner, info-tip.
- Every page works at phone width: no horizontal page scroll, tables scroll inside their card.
- **Page layout.** Every routed screen uses `<app-page title subtitle icon>`: a fixed header (title,
  `[actions]`, `[toolbar]`) over one scrolling body. The shell's `<main>` never scrolls, so the scrollbar
  starts below the header; no nested scrollbars (textareas grow with their content). Menus (`app-menu`)
  for secondary actions: one primary button per screen.
- **Never a blank screen.** The last page is only restored if it matches a route (`isKnownUrl`); `**`
  goes to the user's home; an unreachable API shows a retrying "Can't reach the server" screen
  (`app-server-status`); a lazy chunk that fails to load offers Reload; a missing record says so.
- **Settings** is one area with tabs: Organization (profile and options), People (members),
  AI setup, Users, Activity, Organizations (list, create, delete with the name typed to confirm).
  People and deletion never sit at the bottom of a profile form.

The UI hides what the user's permissions don't allow (`auth.can('users:manage')`); the API enforces it.

## Repo files (same in both apps)

Backend: `pyproject.toml` (ruff, mypy), `requirements.txt`, `requirements-dev.txt`, `Dockerfile`,
`.dockerignore`, `docker-compose.yml`, `.github/workflows/ci.yml`, `.gitattributes`, `.env.example`,
`ARCHITECTURE.md`. Frontend: `eslint.config.js`, `.prettierrc`, `.prettierignore`, `Dockerfile`, `nginx.conf`,
`.dockerignore`, `.github/workflows/ci.yml`, `.gitattributes`, `ARCHITECTURE.md`.
