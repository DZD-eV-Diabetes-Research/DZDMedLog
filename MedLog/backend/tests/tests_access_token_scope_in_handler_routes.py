"""Restricted API tokens on the `in_handler` routes, in-process.

These routes decide in the handler which right a request needs, and some of their branches
need no capability at all (giving up an own role). The resolver only limits capabilities, so
every state change of these routes is sent here with a read, an export and a study-limited
token of an administrator.

The real routers run with an access context built by the real `load_access_context`. The CRUDs
are fakes that only offer reading methods; a refused request that still tried to write would
fail with a server error instead of the expected 403.
"""

import asyncio
import datetime
from types import SimpleNamespace
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from medlogserver.access.context import get_access_context, load_access_context
from medlogserver.access.errors import AccessDenied, access_denied_handler
from medlogserver.access.grants import is_grant_visible
from medlogserver.access.mode import AccessManagementMode
from medlogserver.access.resolver import TokenPreset, TokenScope
from medlogserver.access.roles import GrantScope, GrantSource, RoleKey
from medlogserver.api.routes import routes_access, routes_study, routes_user_management
from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
from medlogserver.db.interview import InterviewCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.db.user import UserCRUD
from medlogserver.db.user_auth import UserAuthCRUD
from medlogserver.model.access_grant import AccessGrant
from medlogserver.model.study import Study
from medlogserver.model.user import User

pytestmark = pytest.mark.no_live_server

STUDY_A = uuid.uuid4()
STUDY_B = uuid.uuid4()
STUDIES = {
    STUDY_A: Study(id=STUDY_A, display_name="Studie A", key="studie-a"),
    STUDY_B: Study(id=STUDY_B, display_name="Studie B", key="studie-b"),
}
OWNER_ID = uuid.uuid4()
OTHER_USER_ID = uuid.uuid4()


def _grant(role, scope=GrantScope.STUDY, study_id=None, user_id=OWNER_ID) -> AccessGrant:
    return AccessGrant(
        user_id=user_id,
        role=role,
        scope=scope,
        study_id=study_id,
        source=GrantSource.MANUAL,
        granted_at=datetime.datetime(2026, 1, 1),
    )


# The token owner administrates the instance and leads both studies.
OWN_ADMIN_GRANT = _grant(RoleKey.ADMIN, scope=GrantScope.INSTANCE)
OWN_STUDY_ADMIN_GRANT_ON_A = _grant(RoleKey.STUDY_ADMIN, study_id=STUDY_A)
OWN_STUDY_ADMIN_GRANT_ON_B = _grant(RoleKey.STUDY_ADMIN, study_id=STUDY_B)
OWN_ALL_STUDIES_GRANT = _grant(RoleKey.EXPORTER, scope=GrantScope.ALL_STUDIES)
OWN_GRANTS = [
    OWN_ADMIN_GRANT,
    OWN_STUDY_ADMIN_GRANT_ON_A,
    OWN_STUDY_ADMIN_GRANT_ON_B,
    OWN_ALL_STUDIES_GRANT,
]
OTHER_USER_GRANT_ON_A = _grant(RoleKey.VIEWER, study_id=STUDY_A, user_id=OTHER_USER_ID)
OTHER_USER_GRANT_ON_B = _grant(RoleKey.VIEWER, study_id=STUDY_B, user_id=OTHER_USER_ID)

READ_TOKEN = TokenScope(preset=TokenPreset.READ)
EXPORT_TOKEN = TokenScope(preset=TokenPreset.EXPORT)
TOKEN_LIMITED_TO_STUDY_A = TokenScope(preset=TokenPreset.FULL, studies=frozenset({STUDY_A}))
RESTRICTED_TOKENS = {
    "read": READ_TOKEN,
    "export": EXPORT_TOKEN,
    "full_limited_to_study_a": TOKEN_LIMITED_TO_STUDY_A,
}


class _FakeGrantCRUD:
    def __init__(self):
        grants = OWN_GRANTS + [OTHER_USER_GRANT_ON_A, OTHER_USER_GRANT_ON_B]
        self.grants = {grant.id: grant for grant in grants}
        self.revoked_grant_ids = []

    async def list_by_user(self, user_id):
        return [grant for grant in self.grants.values() if grant.user_id == user_id]

    async def get(self, grant_id):
        return self.grants.get(grant_id)

    async def list_with_users(self, grant_filter, pagination):
        return [
            (grant, User(id=grant.user_id, user_name=f"user-{grant.user_id}"))
            for grant in self.grants.values()
            if is_grant_visible(grant_filter.visibility, grant)
        ]

    async def count_with_users(self, grant_filter):
        return len(await self.list_with_users(grant_filter, pagination=None))

    async def list_ids_of_active_users_holding(self, *arguments, **keyword_arguments):
        # other administrators exist: the last-admin rule never decides these tests
        return {uuid.uuid4(), uuid.uuid4()}

    async def lock_grants_of_role_until_commit(self, role, scope):
        pass

    async def delete_with_audit_event(self, grant, event):
        self.revoked_grant_ids.append(grant.id)


class _FakeStudyCRUD:
    async def list_access_states(self):
        return [
            SimpleNamespace(
                id=study.id,
                no_permissions=False,
                deactivated=False,
                display_name=study.display_name,
            )
            for study in STUDIES.values()
        ]

    async def get(self, study_id, show_deactivated=False, raise_exception_if_none=None):
        return STUDIES[study_id]


class _FakeUserCRUD:
    async def get(self, user_id=None, show_deactivated=False, raise_exception_if_none=None):
        return User(id=user_id, user_name=f"user-{user_id}")


class _Unreachable:
    """A CRUD no request of these tests may use."""

    def __getattr__(self, name):
        raise AssertionError(f"'{name}' was called although the request should be refused")


def _context(token_scope):
    owner = SimpleNamespace(id=OWNER_ID, deactivated=False)
    return asyncio.run(
        load_access_context(
            _FakeGrantCRUD(),
            _FakeStudyCRUD(),
            owner,
            token_scope=token_scope,
            token_auth_id=uuid.uuid4() if token_scope is not None else None,
        )
    )


def _client(token_scope, grant_crud: _FakeGrantCRUD) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(AccessDenied, access_denied_handler)
    for router in (
        routes_access.fast_api_access_router,
        routes_study.fast_api_study_router,
        routes_user_management.fast_api_user_manage_router,
    ):
        app.include_router(router, prefix="/api")
    context = _context(token_scope)

    async def fixed_context():
        return context

    app.dependency_overrides[get_access_context] = fixed_context
    app.dependency_overrides[AccessGrantCRUD.get_crud] = lambda: grant_crud
    app.dependency_overrides[StudyCRUD.get_crud] = lambda: _FakeStudyCRUD()
    app.dependency_overrides[UserCRUD.get_crud] = lambda: _FakeUserCRUD()
    app.dependency_overrides[UserAuthCRUD.get_crud] = lambda: _Unreachable()
    app.dependency_overrides[AccessAuditEventCRUD.get_crud] = lambda: _Unreachable()
    app.dependency_overrides[InterviewCRUD.get_crud] = lambda: _Unreachable()
    return TestClient(app, raise_server_exceptions=False)


def _assert_token_refusal(response, token_scope: TokenScope):
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["reason"] == "token_scope", body
    assert body["token_preset"] == str(token_scope.preset), body
    assert "API-Token" in body["detail"], body


def _grant_request(role, scope, study_id=None, **fields):
    body = {"user_id": str(OTHER_USER_ID), "role": role, "scope": scope, **fields}
    if study_id is not None:
        body["study_id"] = str(study_id)
    return body


# (label, method, path, request arguments, whether a token limited to study A may do it)
STATE_CHANGES = [
    (
        "grant a role on study A",
        "POST",
        "/api/access/grants",
        {"json": _grant_request(RoleKey.VIEWER, GrantScope.STUDY, STUDY_A)},
        True,
    ),
    (
        "grant a role on study B",
        "POST",
        "/api/access/grants",
        {"json": _grant_request(RoleKey.VIEWER, GrantScope.STUDY, STUDY_B)},
        False,
    ),
    (
        "grant a role on all studies",
        "POST",
        "/api/access/grants",
        {"json": _grant_request(RoleKey.EXPORTER, GrantScope.ALL_STUDIES)},
        False,
    ),
    (
        "grant an instance role",
        "POST",
        "/api/access/grants",
        {"json": _grant_request(RoleKey.USER_MANAGER, GrantScope.INSTANCE)},
        False,
    ),
    (
        "revoke a role of someone else on study A",
        "DELETE",
        f"/api/access/grants/{OTHER_USER_GRANT_ON_A.id}",
        {},
        True,
    ),
    (
        "revoke a role of someone else on study B",
        "DELETE",
        f"/api/access/grants/{OTHER_USER_GRANT_ON_B.id}",
        {},
        False,
    ),
    (
        "change the profile of someone else",
        "PATCH",
        f"/api/user/{OTHER_USER_ID}",
        {"json": {"display_name": "Neuer Name"}},
        False,
    ),
    (
        "deactivate an account",
        "PUT",
        f"/api/user/{OTHER_USER_ID}/deactivated",
        {"json": {"deactivated": True}},
        False,
    ),
    (
        "set the password of someone else",
        "PUT",
        f"/api/user/{OTHER_USER_ID}/password",
        {"data": {"new_password": "never-set-4711", "new_password_repeated": "never-set-4711"}},
        False,
    ),
    (
        "revoke an API token of someone else",
        "DELETE",
        f"/api/user/{OTHER_USER_ID}/api-token/{uuid.uuid4()}",
        {},
        False,
    ),
    (
        "create a study",
        "POST",
        "/api/study",
        {"json": {"display_name": "Neue Studie"}},
        False,
    ),
    (
        "change the key of study A",
        "PATCH",
        f"/api/study/{STUDY_A}",
        {"json": {"key": "neuer-schluessel"}, "params": {"confirm_key_change": "true"}},
        False,
    ),
    (
        "change study B",
        "PATCH",
        f"/api/study/{STUDY_B}",
        {"json": {"display_name": "Umbenannte Studie"}},
        False,
    ),
    (
        "clone study A",
        "POST",
        f"/api/study/{STUDY_A}/clone",
        {"json": {"display_name": "Kopie von Studie A"}},
        False,
    ),
]


def _refused_cases():
    for token_label, token_scope in RESTRICTED_TOKENS.items():
        for label, method, path, request_arguments, allowed_inside_study_a in STATE_CHANGES:
            if token_scope is TOKEN_LIMITED_TO_STUDY_A and allowed_inside_study_a:
                continue
            yield pytest.param(
                token_scope, method, path, request_arguments, id=f"{token_label}: {label}"
            )


@pytest.mark.parametrize("token_scope, method, path, request_arguments", list(_refused_cases()))
def test_restricted_token_can_not_change_what_its_owner_may_change(
    token_scope, method, path, request_arguments
):
    grant_crud = _FakeGrantCRUD()
    response = _client(token_scope, grant_crud).request(method, path, **request_arguments)
    _assert_token_refusal(response, token_scope)
    assert grant_crud.revoked_grant_ids == []


@pytest.mark.parametrize("token_scope", RESTRICTED_TOKENS.values(), ids=RESTRICTED_TOKENS.keys())
def test_restricted_token_can_not_read_the_audit_log_of_the_instance(token_scope):
    response = _client(token_scope, _FakeGrantCRUD()).get("/api/access/audit")
    _assert_token_refusal(response, token_scope)


def test_token_limited_to_a_study_may_revoke_roles_of_others_on_that_study():
    grant_crud = _FakeGrantCRUD()
    client = _client(TOKEN_LIMITED_TO_STUDY_A, grant_crud)
    response = client.delete(f"/api/access/grants/{OTHER_USER_GRANT_ON_A.id}")
    assert response.status_code == 204, response.text
    assert grant_crud.revoked_grant_ids == [OTHER_USER_GRANT_ON_A.id]


def test_restricted_token_still_answers_404_for_a_grant_that_does_not_exist():
    client = _client(TOKEN_LIMITED_TO_STUDY_A, _FakeGrantCRUD())
    assert client.delete(f"/api/access/grants/{uuid.uuid4()}").status_code == 404


def test_emergency_grant_refused_by_the_token_names_the_token_in_idp_mode(monkeypatch):
    """The owner is an administrator and may give emergency access; their token may not."""
    monkeypatch.setattr(
        routes_access, "get_access_management_mode", lambda: AccessManagementMode.IDP
    )
    request = _grant_request(
        RoleKey.VIEWER,
        GrantScope.STUDY,
        STUDY_A,
        reason="Notfall",
        expires_at=(datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=1)).isoformat(),
    )
    response = _client(TOKEN_LIMITED_TO_STUDY_A, _FakeGrantCRUD()).post(
        "/api/access/grants", json=request
    )
    _assert_token_refusal(response, TOKEN_LIMITED_TO_STUDY_A)
    assert response.json()["missing_capability"] == "access.grant_global"


# ── giving up own roles ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "token_scope, own_grant",
    [
        pytest.param(READ_TOKEN, OWN_STUDY_ADMIN_GRANT_ON_A, id="read: role on study A"),
        pytest.param(READ_TOKEN, OWN_ADMIN_GRANT, id="read: instance role"),
        pytest.param(EXPORT_TOKEN, OWN_STUDY_ADMIN_GRANT_ON_A, id="export: role on study A"),
        pytest.param(EXPORT_TOKEN, OWN_ALL_STUDIES_GRANT, id="export: role on all studies"),
        pytest.param(
            TOKEN_LIMITED_TO_STUDY_A, OWN_STUDY_ADMIN_GRANT_ON_B, id="limited to A: role on B"
        ),
        pytest.param(
            TOKEN_LIMITED_TO_STUDY_A, OWN_ALL_STUDIES_GRANT, id="limited to A: all studies"
        ),
        pytest.param(TOKEN_LIMITED_TO_STUDY_A, OWN_ADMIN_GRANT, id="limited to A: instance"),
    ],
)
def test_restricted_token_can_not_give_up_roles_of_its_owner_beyond_its_scope(
    token_scope, own_grant
):
    grant_crud = _FakeGrantCRUD()
    response = _client(token_scope, grant_crud).delete(f"/api/access/grants/{own_grant.id}")
    _assert_token_refusal(response, token_scope)
    assert grant_crud.revoked_grant_ids == []


def test_read_only_token_says_it_may_not_change_the_account_of_its_owner():
    response = _client(READ_TOKEN, _FakeGrantCRUD()).delete(
        f"/api/access/grants/{OWN_STUDY_ADMIN_GRANT_ON_A.id}"
    )
    assert "„Nur lesen“" in response.json()["detail"]
    assert "Konto nicht ändern" in response.json()["detail"]


def test_token_limited_to_studies_names_the_study_of_a_role_it_can_not_give_up():
    response = _client(TOKEN_LIMITED_TO_STUDY_A, _FakeGrantCRUD()).delete(
        f"/api/access/grants/{OWN_STUDY_ADMIN_GRANT_ON_B.id}"
    )
    assert "„Studie B“" in response.json()["detail"]


@pytest.mark.parametrize(
    "token_scope, own_grant",
    [
        pytest.param(None, OWN_ADMIN_GRANT, id="no token: instance role"),
        pytest.param(None, OWN_STUDY_ADMIN_GRANT_ON_B, id="no token: role on study B"),
        pytest.param(
            TokenScope(preset=TokenPreset.FULL), OWN_ALL_STUDIES_GRANT, id="full token"
        ),
        pytest.param(
            TOKEN_LIMITED_TO_STUDY_A, OWN_STUDY_ADMIN_GRANT_ON_A, id="limited to A: role on A"
        ),
    ],
)
def test_owner_may_give_up_own_roles_within_the_scope_of_the_token(token_scope, own_grant):
    grant_crud = _FakeGrantCRUD()
    response = _client(token_scope, grant_crud).delete(f"/api/access/grants/{own_grant.id}")
    assert response.status_code == 204, response.text
    assert grant_crud.revoked_grant_ids == [own_grant.id]


def _revocable_by_me(token_scope):
    response = _client(token_scope, _FakeGrantCRUD()).get("/api/access/grants")
    assert response.status_code == 200, response.text
    return {
        uuid.UUID(row["id"]): (row["revocable_by_me"], row["not_revocable_reason"])
        for row in response.json()["items"]
    }


@pytest.mark.parametrize("token_scope", [READ_TOKEN, EXPORT_TOKEN], ids=["read", "export"])
def test_grant_list_shows_own_roles_as_not_revocable_with_a_read_or_export_token(token_scope):
    listed = _revocable_by_me(token_scope)
    for own_grant in OWN_GRANTS:
        assert listed[own_grant.id] == (False, "token_scope")


def test_grant_list_shows_which_own_roles_a_token_limited_to_studies_may_give_up():
    listed = _revocable_by_me(TOKEN_LIMITED_TO_STUDY_A)
    assert listed[OWN_STUDY_ADMIN_GRANT_ON_A.id] == (True, None)
    assert listed[OWN_STUDY_ADMIN_GRANT_ON_B.id] == (False, "token_scope")
    assert listed[OWN_ALL_STUDIES_GRANT.id] == (False, "token_scope")
    assert listed[OWN_ADMIN_GRANT.id] == (False, "token_scope")
    assert listed[OTHER_USER_GRANT_ON_A.id] == (True, None)
