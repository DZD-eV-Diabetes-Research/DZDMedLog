"""How the access management mode follows the configuration, and what it means for granting."""

import datetime
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from medlogserver.access.context import AccessContext, get_access_context
from medlogserver.access.errors import AccessDenied, access_denied_handler
from medlogserver.access.mode import AccessManagementMode, get_access_management_mode
from medlogserver.access.resolver import GrantInput, StudyState, resolve
from medlogserver.access.roles import GrantScope, GrantSource
from medlogserver.api.routes import routes_access

pytestmark = pytest.mark.no_live_server


def _config(disable_ui=None, role_mapping=None, study_mapping=None):
    provider = SimpleNamespace(
        ROLE_MAPPING=role_mapping or {}, STUDY_PERMISSION_MAPPING=study_mapping or {}
    )
    return SimpleNamespace(
        DISABLE_UI_PERMISSION_MANAGEMENT=disable_ui, AUTH_OIDC_PROVIDERS=[provider]
    )


@pytest.mark.parametrize(
    "config, expected",
    [
        (_config(), AccessManagementMode.UI),
        (_config(disable_ui=False), AccessManagementMode.UI),
        (_config(role_mapping={"group": ["medlog-admin"]}), AccessManagementMode.MIXED),
        (
            _config(study_mapping={"Study": {"group": ["is_study_viewer"]}}),
            AccessManagementMode.MIXED,
        ),
        (
            _config(disable_ui=False, role_mapping={"group": ["medlog-admin"]}),
            AccessManagementMode.MIXED,
        ),
        (_config(disable_ui=True), AccessManagementMode.IDP),
        (_config(disable_ui=True, role_mapping={"group": ["x"]}), AccessManagementMode.IDP),
    ],
)
def test_access_management_mode_follows_the_configuration(config, expected):
    assert get_access_management_mode(config) == expected


def test_access_management_mode_without_any_provider_is_ui():
    config = SimpleNamespace(DISABLE_UI_PERMISSION_MANAGEMENT=None, AUTH_OIDC_PROVIDERS=None)
    assert get_access_management_mode(config) == AccessManagementMode.UI


STUDY = uuid.uuid4()


def _client(role: str, scope: GrantScope, mode: AccessManagementMode, monkeypatch) -> TestClient:
    access = resolve(
        user_active=True,
        grants=[
            GrantInput(
                role=role,
                scope=scope,
                source=GrantSource.MANUAL,
                study_id=STUDY if scope == GrantScope.STUDY else None,
            )
        ],
        studies=[StudyState(STUDY)],
        now=datetime.datetime(2026, 12, 15),
    )
    context = AccessContext(user_id=uuid.uuid4(), user=None, access=access)
    monkeypatch.setattr(routes_access, "get_access_management_mode", lambda: mode)
    app = FastAPI()
    app.add_exception_handler(AccessDenied, access_denied_handler)
    app.include_router(routes_access.fast_api_access_router, prefix="/api")

    async def fixed_context():
        return context

    app.dependency_overrides[get_access_context] = fixed_context
    return TestClient(app)


def _grantable(client: TestClient) -> dict:
    catalog = client.get("/api/access/catalog").json()
    return {role["key"]: role["grantable_by_me"] for role in catalog["roles"]}


def test_in_idp_mode_only_administrators_may_grant_as_an_emergency(monkeypatch):
    study_admin = _client("study_admin", GrantScope.STUDY, AccessManagementMode.IDP, monkeypatch)
    assert _grantable(study_admin)["viewer"] == {"study": False, "all_studies": False}
    admin = _client("admin", GrantScope.INSTANCE, AccessManagementMode.IDP, monkeypatch)
    assert _grantable(admin)["viewer"] == {"study": True, "all_studies": True}
    assert _grantable(admin)["admin"] == {"instance": True}


def test_my_access_reports_the_mode(monkeypatch):
    client = _client("viewer", GrantScope.STUDY, AccessManagementMode.IDP, monkeypatch)
    assert client.get("/api/user/me/access").json()["mode"] == "idp"
