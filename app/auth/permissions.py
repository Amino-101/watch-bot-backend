"""Roles and what each one may do. This module is the only place that decides access.

Routes ask for a permission (`require(Permission.RUNS_START)`), never for a role, and the UI
gets the user's permission list from /auth/me. Adding a role, or moving a capability between roles,
is a change to ROLE_PERMISSIONS only. Which organizations a user sees is decided separately, by
membership (app.auth.deps.org_access).
"""

from enum import StrEnum


class Role(StrEnum):
    ADMIN = "admin"
    MARKETING = "marketing"
    EXECUTIVE = "executive"


class Permission(StrEnum):
    # Reading: everyone.
    ORGS_READ = "orgs:read"
    RESULTS_READ = "results:read"
    ANALYST_READ = "analyst:read"
    # Day-to-day marketing work.
    ORGS_WRITE = "orgs:write"
    SOURCES_WRITE = "sources:write"
    RUNS_START = "runs:start"
    # AI setup and administration.
    ANALYST_WRITE = "analyst:write"
    USERS_MANAGE = "users:manage"
    ACTIVITY_READ = "activity:read"


_EXECUTIVE = {Permission.ORGS_READ, Permission.RESULTS_READ, Permission.ANALYST_READ}
_MARKETING = _EXECUTIVE | {Permission.ORGS_WRITE, Permission.SOURCES_WRITE, Permission.RUNS_START}
_ADMIN: set[Permission] = set(Permission)

ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.ADMIN: frozenset(_ADMIN),
    Role.MARKETING: frozenset(_MARKETING),
    Role.EXECUTIVE: frozenset(_EXECUTIVE),
}

ROLE_INFO: dict[Role, tuple[str, str]] = {
    Role.ADMIN: ("Admin", "Everything, including the AI connection, users and the activity log, in every organization."),
    Role.MARKETING: (
        "Marketing",
        "Sets up companies and competitors, runs analyses and reads briefs in their organizations. Sees the AI setup but can't change it.",
    ),
    Role.EXECUTIVE: ("Executive", "Reads briefs in their organizations only."),
}


def permissions_for(role: str) -> frozenset[Permission]:
    try:
        return ROLE_PERMISSIONS[Role(role)]
    except ValueError:
        return frozenset()  # unknown role (e.g. removed): no access at all


def role_label(role: str) -> str:
    try:
        return ROLE_INFO[Role(role)][0]
    except ValueError:
        return role
