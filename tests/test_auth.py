"""Sign-in, roles and permissions, who may see which organization, and the activity log."""

import base64
import hashlib
import re
import uuid

import httpx
import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select

from app.auth.permissions import ROLE_PERMISSIONS, Permission, Role
from app.main import app
from app.models import User
from tests.conftest import ADMIN, OTHER_PASSWORD, new_client, sign_in_as

ORG = {"name": "Example Co", "company": "Example Co"}
NEW_PASSWORD = "Fresh-Passw0rd!"

# Reachable without signing in.
PUBLIC = {("GET", "/api/v1/auth/setup-status"), ("POST", "/api/v1/auth/setup"), ("POST", "/api/v1/auth/login"), ("POST", "/api/v1/auth/logout")}
# Need a signed-in user but no particular permission.
ANY_SIGNED_IN = {("GET", "/api/v1/auth/me"), ("POST", "/api/v1/auth/change-password")}


def _api_routes() -> list[tuple[str, str, APIRoute]]:
    return [
        (method, route.path, route)
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/api/v1")
        for method in route.methods
    ]


def _url(path: str) -> str:
    return re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)


def _permissions(route: APIRoute) -> tuple:
    """The permissions a route requires, read from its require(...) dependency."""
    found: list = []

    def walk(dependant) -> None:
        for dep in dependant.dependencies:
            found.extend(getattr(dep.call, "permissions", ()))
            walk(dep)

    walk(route.dependant)
    return tuple(found)


# ---------------------------------------------------------------- guarantees over every route


async def test_every_route_needs_a_session_except_sign_in(anon):
    for method, path, _ in _api_routes():
        if (method, path) in PUBLIC:
            continue
        r = await anon.request(method, _url(path), json={})
        assert r.status_code == 401, f"{method} {path} answered {r.status_code} without a session"


def test_every_route_declares_a_permission():
    missing = [f"{method} {path}" for method, path, route in _api_routes() if (method, path) not in PUBLIC | ANY_SIGNED_IN and not _permissions(route)]
    assert not missing, f"Routes without require(...): {missing}"


@pytest.mark.parametrize("role", list(Role))
async def test_each_role_gets_exactly_its_permissions(role, client):
    ac = client if role == Role.ADMIN else await sign_in_as(client.maker, f"{role}@example.com", role=role)
    try:
        granted = ROLE_PERMISSIONS[role]
        for method, path, route in _api_routes():
            needed = _permissions(route)
            if not needed or (method, path) in PUBLIC:
                continue
            r = await ac.request(method, _url(path), json={})
            allowed = all(p in granted for p in needed)
            assert (r.status_code == 403) != allowed, f"{role} {method} {path} -> {r.status_code} (needs {needed})"
    finally:
        if ac is not client:
            await ac.aclose()


def test_roles():
    marketing, executive = ROLE_PERMISSIONS[Role.MARKETING], ROLE_PERMISSIONS[Role.EXECUTIVE]
    assert {Permission.ANALYST_WRITE, Permission.USERS_MANAGE, Permission.ACTIVITY_READ}.isdisjoint(marketing)
    assert {Permission.ORGS_WRITE, Permission.SOURCES_WRITE, Permission.RUNS_START} <= marketing
    assert executive == {Permission.ORGS_READ, Permission.RESULTS_READ, Permission.ANALYST_READ}


async def test_writes_need_the_csrf_header(client):
    async with httpx.AsyncClient(transport=client._transport, base_url="http://test", cookies=client.cookies) as bare:
        assert (await bare.post("/api/v1/orgs", json=ORG)).status_code == 403
        assert (await bare.get("/api/v1/orgs")).status_code == 200


# ---------------------------------------------------------------- accounts and sign-in


async def test_setup_happens_once_and_signs_in(anon):
    assert (await anon.get("/api/v1/auth/setup-status")).json() == {"needs_setup": True}
    assert (await anon.get("/api/v1/orgs")).status_code == 401
    weak = await anon.post("/api/v1/auth/setup", json={**ADMIN, "password": "short"})
    assert weak.status_code == 422
    resp = await anon.post("/api/v1/auth/setup", json=ADMIN)
    assert resp.status_code == 201 and resp.json()["role"] == "admin"
    assert "users:manage" in resp.json()["permissions"]
    assert (await anon.get("/api/v1/auth/me")).json()["email"] == ADMIN["email"]
    assert (await anon.get("/api/v1/auth/setup-status")).json() == {"needs_setup": False}
    again = await anon.post("/api/v1/auth/setup", json={**ADMIN, "email": "other@example.com"})
    assert again.status_code == 409


async def test_existing_organizations_become_the_first_admins(anon):
    from app.services.watchlist import seed_if_empty

    assert await seed_if_empty(anon.maker)
    await anon.post("/api/v1/auth/setup", json=ADMIN)
    orgs = (await anon.get("/api/v1/orgs")).json()
    assert [(o["name"], o["my_role"]) for o in orgs] == [("Northwind Tasks", "owner")]


async def test_wrong_passwords_lock_the_account(client):
    await client.post("/api/v1/auth/logout")
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    for _ in range(5):
        assert (await client.post("/api/v1/auth/login", json={"email": ADMIN["email"], "password": "nope"})).status_code == 401
    # Locked: even the right password is refused, with the same answer.
    blocked = await client.post("/api/v1/auth/login", json={"email": ADMIN["email"], "password": ADMIN["password"]})
    assert blocked.status_code == 401
    async with client.maker() as db:
        admin = await db.scalar(select(User).where(User.email == ADMIN["email"]))
        assert admin is not None and admin.locked_until is not None


async def test_an_admin_unlocks_an_account(client):
    other = await sign_in_as(client.maker, "lou@example.com")
    try:
        await other.post("/api/v1/auth/logout")
        for _ in range(5):
            await other.post("/api/v1/auth/login", json={"email": "lou@example.com", "password": "nope"})
        assert (await other.post("/api/v1/auth/login", json={"email": "lou@example.com", "password": OTHER_PASSWORD})).status_code == 401
        lou = next(u for u in (await client.get("/api/v1/users")).json() if u["email"] == "lou@example.com")
        assert (await client.post(f"/api/v1/users/{lou['id']}/unlock")).status_code == 200
        assert (await other.post("/api/v1/auth/login", json={"email": "lou@example.com", "password": OTHER_PASSWORD})).status_code == 200
    finally:
        await other.aclose()


async def test_sign_in_is_case_insensitive_and_unknown_emails_look_the_same(client):
    await client.post("/api/v1/auth/logout")
    ok = await client.post("/api/v1/auth/login", json={"email": "ADMIN@Example.com ", "password": ADMIN["password"]})
    assert ok.status_code == 200
    unknown = await client.post("/api/v1/auth/login", json={"email": "ghost@example.com", "password": ADMIN["password"]})
    wrong = await client.post("/api/v1/auth/login", json={"email": ADMIN["email"], "password": "wrong-Passw0rd"})
    assert unknown.status_code == wrong.status_code == 401 and unknown.json() == wrong.json()


async def test_legacy_scrypt_password_signs_in_and_is_rehashed(client):
    """Accounts from before the shared auth package keep working and move to Argon2id."""
    salt = b"0123456789abcdef"
    digest = hashlib.scrypt(b"Old-scrypt-passw0rd", salt=salt, n=16384, r=8, p=1, dklen=32)
    legacy = f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"
    async with client.maker() as db:
        db.add(User(email="old@example.com", full_name="Old", role="marketing", password_hash=legacy))
        await db.commit()
    async with new_client() as c:
        assert (await c.post("/api/v1/auth/login", json={"email": "old@example.com", "password": "wrong"})).status_code == 401
        assert (await c.post("/api/v1/auth/login", json={"email": "old@example.com", "password": "Old-scrypt-passw0rd"})).status_code == 200
    async with client.maker() as db:
        stored = await db.scalar(select(User.password_hash).where(User.email == "old@example.com"))
        assert stored is not None and stored.startswith("$argon2id$")


async def test_new_users_get_a_temporary_password_they_must_change(client):
    created = await client.post("/api/v1/users", json={"email": "Dan@Example.com", "full_name": "Dan", "role": "executive"})
    assert created.status_code == 201, created.text
    temp = created.json()["temporary_password"]
    assert created.json()["user"]["email"] == "dan@example.com"
    async with new_client() as dan:
        assert (await dan.post("/api/v1/auth/login", json={"email": "dan@example.com", "password": temp})).json()["must_change_password"]
        held = await dan.get("/api/v1/orgs")
        assert held.status_code == 403 and held.headers["X-Password-Change"] == "required"
        changed = await dan.post("/api/v1/auth/change-password", json={"current_password": temp, "new_password": NEW_PASSWORD})
        assert changed.status_code == 200 and not changed.json()["must_change_password"]
        assert (await dan.get("/api/v1/orgs")).status_code == 200
        # An executive reads but can't change anything.
        assert (await dan.post("/api/v1/orgs", json=ORG)).status_code == 403


async def test_admins_cannot_lock_everyone_out(client):
    me = (await client.get("/api/v1/auth/me")).json()
    assert (await client.patch(f"/api/v1/users/{me['id']}", json={"role": "marketing"})).status_code == 409
    assert (await client.patch(f"/api/v1/users/{me['id']}", json={"is_active": False})).status_code == 409


async def test_deactivating_or_resetting_a_user_ends_their_sessions(client):
    other = await sign_in_as(client.maker, "carol@example.com")
    try:
        carol = next(u for u in (await client.get("/api/v1/users")).json() if u["email"] == "carol@example.com")
        assert (await other.get("/api/v1/auth/me")).status_code == 200
        reset = await client.post(f"/api/v1/users/{carol['id']}/reset-password")
        assert reset.status_code == 200
        assert (await other.get("/api/v1/auth/me")).status_code == 401
        temp = reset.json()["temporary_password"]
        assert (await other.post("/api/v1/auth/login", json={"email": "carol@example.com", "password": temp})).status_code == 200
        await client.patch(f"/api/v1/users/{carol['id']}", json={"is_active": False})
        assert (await other.get("/api/v1/auth/me")).status_code == 401
        assert (await other.post("/api/v1/auth/login", json={"email": "carol@example.com", "password": temp})).status_code == 401
    finally:
        await other.aclose()


async def test_changing_your_password_keeps_this_browser_and_ends_others(client):
    async with new_client() as elsewhere:
        await elsewhere.post("/api/v1/auth/login", json={"email": ADMIN["email"], "password": ADMIN["password"]})
        bad = await client.post("/api/v1/auth/change-password", json={"current_password": "wrong", "new_password": NEW_PASSWORD})
        assert bad.status_code == 422
        ok = await client.post("/api/v1/auth/change-password", json={"current_password": ADMIN["password"], "new_password": NEW_PASSWORD})
        assert ok.status_code == 200
        assert (await client.get("/api/v1/auth/me")).status_code == 200
        assert (await elsewhere.get("/api/v1/auth/me")).status_code == 401


async def test_activity_log_records_who_did_what(client):
    await client.post("/api/v1/orgs", json=ORG)
    other = await sign_in_as(client.maker, "mo@example.com")
    try:
        assert (await other.get("/api/v1/activity")).status_code == 403
    finally:
        await other.aclose()
    page = (await client.get("/api/v1/activity")).json()
    assert {"auth.setup", "org.created", "auth.login"} <= {e["action"] for e in page["items"]}
    assert page["total"] == len(page["items"])


# ---------------------------------------------------------------- organizations


async def test_users_only_see_their_organizations(client):
    org = (await client.post("/api/v1/orgs", json=ORG)).json()
    comp = (await client.post(f"/api/v1/orgs/{org['id']}/competitors", json={"name": "Acme", "sources": [{"label": "b", "url": "https://acme.com/feed/", "kind": "rss"}]})).json()
    source_id = comp["sources"][0]["id"]
    outsider = await sign_in_as(client.maker, "eve@example.com")
    try:
        assert (await outsider.get("/api/v1/orgs")).json() == []
        for method, url in [
            ("GET", f"/api/v1/orgs/{org['id']}"),
            ("PATCH", f"/api/v1/orgs/{org['id']}"),
            ("GET", f"/api/v1/orgs/{org['id']}/members"),
            ("GET", f"/api/v1/orgs/{org['id']}/competitors"),
            ("GET", f"/api/v1/competitors/{comp['id']}"),
            ("PATCH", f"/api/v1/competitors/{comp['id']}"),
            ("DELETE", f"/api/v1/sources/{source_id}"),
            ("POST", f"/api/v1/orgs/{org['id']}/runs"),
            ("GET", f"/api/v1/orgs/{org['id']}/runs"),
            ("GET", f"/api/v1/orgs/{org['id']}/export"),
        ]:
            resp = await outsider.request(method, url, json={} if method != "GET" else None)
            assert resp.status_code == 404, (method, url, resp.status_code)  # not 403: ids aren't confirmed

        # Added as a member, they can work on it but not manage it.
        await client.post(f"/api/v1/orgs/{org['id']}/members", json={"email": "eve@example.com"})
        assert (await outsider.get(f"/api/v1/competitors/{comp['id']}")).status_code == 200
        assert [o["my_role"] for o in (await outsider.get("/api/v1/orgs")).json()] == ["member"]
        assert (await outsider.delete(f"/api/v1/orgs/{org['id']}")).status_code == 403
        assert (await outsider.post(f"/api/v1/orgs/{org['id']}/members", json={"email": ADMIN["email"]})).status_code == 403
    finally:
        await outsider.aclose()


async def test_an_organization_keeps_an_owner(client):
    org = (await client.post("/api/v1/orgs", json=ORG)).json()
    me = (await client.get("/api/v1/auth/me")).json()
    url = f"/api/v1/orgs/{org['id']}/members/{me['id']}"
    assert (await client.patch(url, json={"role": "member"})).status_code == 409
    assert (await client.delete(url)).status_code == 409
    assert (await client.post(f"/api/v1/orgs/{org['id']}/members", json={"email": "nobody@example.com"})).status_code == 404


async def test_marketing_cannot_change_the_ai_connection_or_users(client):
    member = await sign_in_as(client.maker, "bob@example.com")
    try:
        assert (await member.get("/api/v1/analyst")).status_code == 200
        body = {"provider": "google", "model": "gemini-3.5-flash", "api_key": "a-new-key-123"}
        assert (await member.put("/api/v1/analyst", json=body)).status_code == 403
        assert (await member.post("/api/v1/analyst/test", json=body)).status_code == 403
        assert (await member.get("/api/v1/users")).status_code == 403
    finally:
        await member.aclose()
    users = (await client.get("/api/v1/users")).json()
    assert {u["email"] for u in users} == {ADMIN["email"], "bob@example.com"}


# ---------------------------------------------------------------- HTTP


async def test_cross_origin_writes_are_refused(client):
    resp = await client.post("/api/v1/orgs", json=ORG, headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    ok = await client.post("/api/v1/orgs", json=ORG, headers={"Origin": "http://localhost:4210"})
    assert ok.status_code == 201
    assert ok.headers["X-Content-Type-Options"] == "nosniff" and ok.headers["X-Request-ID"]
    assert ok.headers["Cache-Control"] == "no-store"


async def test_session_cookie_is_http_only(anon):
    resp = await anon.post("/api/v1/auth/setup", json=ADMIN)
    cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


async def test_health_and_readiness(anon):
    assert (await anon.get("/health")).json() == {"status": "ok"}
    assert (await anon.get("/ready")).json() == {"status": "ok", "database": "up"}
