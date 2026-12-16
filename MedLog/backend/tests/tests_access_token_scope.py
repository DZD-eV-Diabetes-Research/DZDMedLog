"""The scope of managed API tokens in the access context and the guards, in-process.

The real `get_access_context` runs against fake CRUDs. The login check is replaced by a stand-in
that marks the request as authenticated by a managed token, like `get_current_user` does. The
token management endpoints and the live login check are covered by
`tests_api_token_management.py`.
"""

import asyncio
import json
from types import SimpleNamespace
import uuid

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

from medlogserver.access.capabilities import Capability
from medlogserver.access.context import AccessContext, load_access_context
from medlogserver.access.errors import AccessDenied, access_denied_handler
from medlogserver.access.guards import (
    RequireAnyStudy,
    RequireGlobal,
    RequireStudy,
    StudyGuard,
    login_only,
)
from medlogserver.access.resolver import TokenPreset, TokenScope
from medlogserver.access.roles import GrantScope, GrantSource, RoleKey
from medlogserver.access.token_scope import build_scope_for_new_token, read_stored_token_scope
from medlogserver.api.auth.security import get_current_user
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuth

pytestmark = pytest.mark.no_live_server

STUDY_A = uuid.uuid4()
STUDY_B = uuid.uuid4()
STUDY_OF_SOMEONE_ELSE = uuid.uuid4()
STUDY_NAMES = {STUDY_A: "Studie A", STUDY_B: "Studie B", STUDY_OF_SOMEONE_ELSE: "Fremde Studie"}


class FakeGrantCRUD:
    def __init__(self, grants):
        self.grants = grants

    async def list_by_user(self, user_id):
        return self.grants


class FakeStudyCRUD:
    async def list_access_states(self):
        return [
            SimpleNamespace(
                id=study_id, no_permissions=False, deactivated=False, display_name=name
            )
            for study_id, name in STUDY_NAMES.items()
        ]


def _stored_grant(role, scope=GrantScope.STUDY, study_id=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=role,
        scope=scope,
        source=GrantSource.MANUAL,
        study_id=study_id,
        expires_at=None,
    )


def _managed_token(token_scope=None, stored_scope=None) -> UserAuth:
    if token_scope is not None:
        stored_scope = token_scope.to_stored()
    return UserAuth(
        user_id=uuid.uuid4(),
        auth_source_type=AllowedAuthSchemeType.api_token,
        api_token_source_user_auth_id=None,
        scope=stored_scope,
    )


# The owner: study admin in A, exporter in B, administrator of the instance.
OWNER_GRANTS = [
    _stored_grant(RoleKey.STUDY_ADMIN, study_id=STUDY_A),
    _stored_grant(RoleKey.EXPORTER, study_id=STUDY_B),
    _stored_grant(RoleKey.ADMIN, scope=GrantScope.INSTANCE),
]


def _client(token: UserAuth | None, grants=OWNER_GRANTS) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(AccessDenied, access_denied_handler)
    user = SimpleNamespace(id=uuid.uuid4(), deactivated=False)

    async def logged_in_user(request: Request):
        if token is not None:
            request.state.managed_api_token = token
            request.state.api_token_id = token.id
        return user

    app.dependency_overrides[get_current_user] = logged_in_user
    app.dependency_overrides[AccessGrantCRUD.get_crud] = lambda: FakeGrantCRUD(grants)
    app.dependency_overrides[StudyCRUD.get_crud] = lambda: FakeStudyCRUD()

    @app.get("/api/study/{study_id}/data")
    async def read_data(guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ))):
        return {"ok": True}

    @app.post("/api/study/{study_id}/data")
    async def write_data(guard: StudyGuard = Security(RequireStudy(Capability.DATA_WRITE))):
        return {"ok": True}

    @app.post("/api/study/{study_id}/export")
    async def run_export(guard: StudyGuard = Security(RequireStudy(Capability.EXPORT_RUN))):
        return {"ok": True}

    @app.get("/api/user")
    async def list_users(context: AccessContext = Security(RequireGlobal(Capability.USER_READ))):
        return {"ok": True}

    @app.post("/api/drug/custom")
    async def custom_drug(
        context: AccessContext = Security(RequireAnyStudy(Capability.DATA_WRITE)),
    ):
        return {"ok": True}

    @app.get("/api/user/me")
    async def get_me(context: AccessContext = Depends(login_only)):
        return {"token_auth_id": str(context.token_auth_id)}

    @app.patch("/api/user/me")
    async def update_me(context: AccessContext = Depends(login_only)):
        return {"ok": True}

    return TestClient(app)


def _assert_token_refusal(response, preset: TokenPreset):
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["reason"] == "token_scope"
    assert body["token_preset"] == str(preset)
    assert "API-Token" in body["detail"]


def test_request_without_managed_token_has_the_full_rights_of_the_user():
    client = _client(token=None)
    assert client.post(f"/api/study/{STUDY_A}/data").status_code == 200
    assert client.get("/api/user").status_code == 200
    assert client.patch("/api/user/me").status_code == 200


def test_managed_token_without_stored_scope_has_the_full_rights_of_its_owner():
    """Tokens created before presets existed have no scope and keep working as before."""
    client = _client(token=_managed_token())
    assert client.post(f"/api/study/{STUDY_A}/data").status_code == 200
    assert client.post(f"/api/study/{STUDY_B}/export").status_code == 200
    assert client.get("/api/user").status_code == 200
    assert client.patch("/api/user/me").status_code == 200


def test_read_only_token_reads_but_does_not_write_or_export():
    client = _client(_managed_token(TokenScope(preset=TokenPreset.READ)))
    assert client.get(f"/api/study/{STUDY_A}/data").status_code == 200
    assert client.get(f"/api/study/{STUDY_B}/data").status_code == 200
    refused = client.post(f"/api/study/{STUDY_A}/data")
    _assert_token_refusal(refused, TokenPreset.READ)
    assert refused.json()["missing_capability"] == Capability.DATA_WRITE
    assert "„Nur lesen“" in refused.json()["detail"]
    _assert_token_refusal(client.post(f"/api/study/{STUDY_B}/export"), TokenPreset.READ)


def test_export_token_exports_but_does_not_write():
    client = _client(_managed_token(TokenScope(preset=TokenPreset.EXPORT)))
    assert client.post(f"/api/study/{STUDY_A}/export").status_code == 200
    assert client.post(f"/api/study/{STUDY_B}/export").status_code == 200
    _assert_token_refusal(client.post(f"/api/study/{STUDY_A}/data"), TokenPreset.EXPORT)
    _assert_token_refusal(client.post("/api/drug/custom"), TokenPreset.EXPORT)


@pytest.mark.parametrize("preset", [TokenPreset.READ, TokenPreset.EXPORT])
def test_restricted_token_refuses_instance_rights_of_its_owner(preset):
    client = _client(_managed_token(TokenScope(preset=preset)))
    refused = client.get("/api/user")
    _assert_token_refusal(refused, preset)
    assert refused.json()["missing_capability"] == Capability.USER_READ


def test_token_limited_to_studies_says_why_another_study_of_its_owner_is_refused():
    client = _client(
        _managed_token(TokenScope(preset=TokenPreset.FULL, studies=frozenset({STUDY_A})))
    )
    assert client.post(f"/api/study/{STUDY_A}/data").status_code == 200
    refused = client.get(f"/api/study/{STUDY_B}/data")
    _assert_token_refusal(refused, TokenPreset.FULL)
    assert "„Studie B“" in refused.json()["detail"]


def test_token_limited_to_studies_loses_the_instance_rights_of_its_owner():
    client = _client(
        _managed_token(TokenScope(preset=TokenPreset.FULL, studies=frozenset({STUDY_A})))
    )
    refused = client.get("/api/user")
    _assert_token_refusal(refused, TokenPreset.FULL)
    assert refused.json()["missing_capability"] == Capability.USER_READ
    assert "ganze Instanz" in refused.json()["detail"]


def test_token_does_not_reveal_studies_its_owner_can_not_see():
    grants = [_stored_grant(RoleKey.INTERVIEWER, study_id=STUDY_A)]
    client = _client(
        _managed_token(TokenScope(preset=TokenPreset.READ, studies=frozenset({STUDY_A}))),
        grants=grants,
    )
    assert client.get(f"/api/study/{STUDY_OF_SOMEONE_ELSE}/data").status_code == 404
    # a right the owner does not hold is refused as missing, naming the roles that give it
    refused = client.post(f"/api/study/{STUDY_A}/export")
    assert refused.status_code == 403
    assert refused.json()["reason"] == "missing_capability"


def test_token_whose_studies_do_not_hold_a_right_says_so():
    """The owner writes in study A, the token only reaches study B."""
    grants = [
        _stored_grant(RoleKey.INTERVIEWER, study_id=STUDY_A),
        _stored_grant(RoleKey.VIEWER, study_id=STUDY_B),
    ]
    client = _client(
        _managed_token(TokenScope(preset=TokenPreset.FULL, studies=frozenset({STUDY_B}))),
        grants=grants,
    )
    refused = client.post("/api/drug/custom")
    _assert_token_refusal(refused, TokenPreset.FULL)
    assert refused.json()["missing_capability"] == Capability.DATA_WRITE


@pytest.mark.parametrize("preset", [TokenPreset.READ, TokenPreset.EXPORT])
def test_restricted_token_reads_but_does_not_change_the_own_account(preset):
    client = _client(_managed_token(TokenScope(preset=preset)))
    assert client.get("/api/user/me").status_code == 200
    _assert_token_refusal(client.patch("/api/user/me"), preset)


def test_full_token_limited_to_studies_may_change_the_own_account():
    client = _client(
        _managed_token(TokenScope(preset=TokenPreset.FULL, studies=frozenset({STUDY_A})))
    )
    assert client.patch("/api/user/me").status_code == 200


def test_access_context_names_the_token_for_the_audit_log():
    token = _managed_token(TokenScope(preset=TokenPreset.READ))
    response = _client(token).get("/api/user/me")
    assert response.json() == {"token_auth_id": str(token.id)}


def test_token_with_an_unreadable_scope_is_refused():
    client = _client(_managed_token(stored_scope='{"preset": "everything"}'))
    assert client.get(f"/api/study/{STUDY_A}/data").status_code == 401
    client = _client(_managed_token(stored_scope="not json"))
    assert client.get("/api/user/me").status_code == 401


def test_api_token_on_a_browser_only_route_is_refused_as_token_scope():
    from medlogserver.api.auth.security import get_current_user_by_session

    # Any token, also one with full access, so the refusal comes before the token is looked up.
    with pytest.raises(AccessDenied) as raised:
        asyncio.run(
            get_current_user_by_session(
                request=Request({"type": "http"}),
                user_session_crud=None,
                user_auth_crud=None,
                user_crud=None,
                api_token=HTTPAuthorizationCredentials(scheme="Bearer", credentials="any-token"),
            )
        )
    assert raised.value.status_code == 403
    assert raised.value.reason == "token_scope"
    assert "Anmeldung im Browser" in raised.value.detail


def test_token_without_stored_scope_keeps_full_rights_and_stored_scope_reads_back_unchanged():
    assert read_stored_token_scope(_managed_token()) is None
    token_scope = TokenScope(preset=TokenPreset.EXPORT, studies=frozenset({STUDY_A, STUDY_B}))
    assert read_stored_token_scope(_managed_token(token_scope)) == token_scope
    assert json.loads(TokenScope().to_stored())["studies"] == ["*"]


def _owner_access(grants):
    user = SimpleNamespace(id=uuid.uuid4(), deactivated=False)
    context = asyncio.run(load_access_context(FakeGrantCRUD(grants), FakeStudyCRUD(), user))
    return context.access


def test_new_token_may_only_name_studies_its_owner_can_see():
    owner_access = _owner_access([_stored_grant(RoleKey.VIEWER, study_id=STUDY_A)])
    token_scope = build_scope_for_new_token(owner_access, TokenPreset.READ, [STUDY_A])
    assert token_scope == TokenScope(preset=TokenPreset.READ, studies=frozenset({STUDY_A}))
    assert build_scope_for_new_token(owner_access, TokenPreset.EXPORT, None).studies is None
    with pytest.raises(HTTPException) as refusal:
        build_scope_for_new_token(owner_access, TokenPreset.READ, [STUDY_A, STUDY_B])
    assert refusal.value.status_code == 422
    assert str(STUDY_B) in refusal.value.detail
