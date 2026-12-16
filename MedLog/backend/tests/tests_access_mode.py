"""How the access management mode follows the configuration, and what it means for granting."""

import datetime
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from medlogserver.access.context import AccessContext, get_access_context
from medlogserver.access.errors import AccessDenied, access_denied_handler
from medlogserver.access.mode import AccessManagementMode, get_access_management_mode
from medlogserver.access.resolver import GrantInput, StudyState, resolve
from medlogserver.access.roles import GrantScope, GrantSource
from medlogserver.api.routes import routes_access
from medlogserver.config import Config

pytestmark = pytest.mark.no_live_server


PROVIDER = {
    "PROVIDER_DISPLAY_NAME": "Mode IdP",
    "CONFIGURATION_ENDPOINT": "https://idp.example.com/.well-known/openid-configuration",
    "CLIENT_ID": "medlog",
    "CLIENT_SECRET": "secret",
}
ROLE_MAPPING = {"ROLE_MAPPING": {"group": ["admin"]}}
STUDY_MAPPING = {"STUDY_PERMISSION_MAPPING": {"study-key": {"group": ["viewer"]}}}


def _config(mode=None, disable_ui=None, providers=None, **settings) -> Config:
    """A real configuration; every mode setting is passed explicitly, so the environment of
    the test run (the live suite's provider, Instance's mode) does not leak in."""
    return Config(
        ACCESS_MANAGEMENT_MODE=mode,
        DISABLE_UI_PERMISSION_MANAGEMENT=disable_ui,
        AUTH_OIDC_PROVIDERS=providers if providers is not None else [],
        AUTH_OIDC_TOKEN_STORAGE_SECRET="test-storage-secret",
        **settings,
    )


def _provider(**mapping):
    return {**PROVIDER, **mapping}


@pytest.mark.parametrize(
    "settings, expected",
    [
        (dict(mode="ui"), "ui"),
        (dict(mode="mixed"), "mixed"),
        (dict(mode="mixed", providers=[_provider(**ROLE_MAPPING)]), "mixed"),
        (dict(mode="idp", providers=[_provider(**ROLE_MAPPING)]), "idp"),
        (dict(mode="idp", providers=[_provider(**STUDY_MAPPING)]), "idp"),
        (dict(), "ui"),
        (dict(providers=[_provider()]), "ui"),
        (dict(providers=[_provider(**ROLE_MAPPING)]), "mixed"),
        (dict(providers=[_provider(**STUDY_MAPPING)]), "mixed"),
        (dict(providers=[_provider(ENABLED=False, **ROLE_MAPPING)]), "mixed"),
        (dict(disable_ui=True), "mixed"),
        (dict(disable_ui=True, providers=[_provider()]), "mixed"),
        (dict(disable_ui=True, providers=[_provider(**ROLE_MAPPING)]), "idp"),
        (dict(disable_ui=True, providers=[_provider(**STUDY_MAPPING)]), "idp"),
        (dict(disable_ui=False), "ui"),
        (dict(disable_ui=False, providers=[_provider(**ROLE_MAPPING)]), "mixed"),
        (dict(mode="mixed", disable_ui=True), "mixed"),
    ],
    ids=[
        "ui",
        "mixed",
        "mixed-with-mapping",
        "idp-with-role-mapping",
        "idp-with-study-mapping",
        "unset",
        "unset-provider-without-mapping",
        "unset-role-mapping",
        "unset-study-mapping",
        "unset-mapping-of-a-provider-not-marked-enabled",
        "old-true-without-provider",
        "old-true-provider-without-mapping",
        "old-true-with-role-mapping",
        "old-true-with-study-mapping",
        "old-false",
        "old-false-with-mapping",
        "new-setting-wins-over-the-old",
    ],
)
def test_access_management_mode_follows_the_setting_and_translates_the_old_one(settings, expected):
    config = _config(**settings)
    assert get_access_management_mode(config) == AccessManagementMode(expected)
    # The web client hides the management controls exactly in idp mode.
    assert config.is_ui_permission_management_disabled() is (expected == "idp")


@pytest.mark.parametrize(
    "settings, expected_warning",
    [
        (dict(), None),
        (dict(disable_ui=True), "ACCESS_MANAGEMENT_MODE=mixed"),
        (
            dict(disable_ui=True, providers=[_provider(**ROLE_MAPPING)]),
            "ACCESS_MANAGEMENT_MODE=idp",
        ),
        (
            dict(disable_ui=False, providers=[_provider(**ROLE_MAPPING)]),
            "ACCESS_MANAGEMENT_MODE=mixed",
        ),
        (dict(disable_ui=False), "ACCESS_MANAGEMENT_MODE=ui"),
        (dict(mode="mixed", disable_ui=True), "ignored"),
    ],
)
def test_old_permission_management_setting_names_its_replacement(settings, expected_warning):
    warnings = [
        warning
        for warning in _config(**settings).get_config_deprecation_warnings()
        if "DISABLE_UI_PERMISSION_MANAGEMENT" in warning
    ]
    if expected_warning is None:
        assert warnings == []
    else:
        [warning] = warnings
        assert expected_warning in warning


def _permission_management_warning(config: Config) -> str:
    [warning] = [
        warning
        for warning in config.get_config_deprecation_warnings()
        if "DISABLE_UI_PERMISSION_MANAGEMENT" in warning
    ]
    return warning


def test_old_setting_true_warns_that_the_api_now_refuses_manual_grants_too():
    """The old flag only hid the controls in the web client while the API kept accepting
    grants. Its translation `idp` closes the API as well, so the warning must not promise
    unchanged behaviour and must name `mixed` as the way to keep the API open."""
    warning = _permission_management_warning(
        _config(disable_ui=True, providers=[_provider(**ROLE_MAPPING)])
    )
    assert "became ACCESS_MANAGEMENT_MODE=idp" in warning
    assert PROVIDER["PROVIDER_DISPLAY_NAME"] in warning
    assert "keeps the current behaviour" not in warning
    assert "refuses manual grants through the API" in warning
    assert "emergency grants" in warning
    assert "ACCESS_MANAGEMENT_MODE=mixed" in warning


@pytest.mark.parametrize(
    "providers", [[], [_provider()]], ids=["no-provider", "provider-without-mapping"]
)
def test_old_setting_true_without_a_mapping_becomes_mixed_and_says_why(providers):
    """idp mode without a mapping would leave nobody able to get lasting rights, so the old
    flag becomes the open `mixed` mode, and the operator learns why it is not idp."""
    config = _config(disable_ui=True, providers=providers)
    assert get_access_management_mode(config) == AccessManagementMode.MIXED
    warning = _permission_management_warning(config)
    assert "became ACCESS_MANAGEMENT_MODE=mixed, not idp" in warning
    assert "no OIDC provider maps groups to rights" in warning
    assert "ROLE_MAPPING" in warning and "STUDY_PERMISSION_MAPPING" in warning


@pytest.mark.parametrize(
    "providers",
    [
        [_provider(**ROLE_MAPPING)],
        [_provider(**STUDY_MAPPING)],
        [_provider(), _provider(PROVIDER_DISPLAY_NAME="Second IdP", **ROLE_MAPPING)],
    ],
    ids=["role-mapping", "study-mapping", "mapping-on-the-second-provider"],
)
def test_explicit_ui_mode_with_a_group_mapping_stops_the_start(providers):
    with pytest.raises(ValidationError) as error:
        _config(mode="ui", providers=providers)
    message = str(error.value)
    assert "ACCESS_MANAGEMENT_MODE" in message
    assert providers[-1]["PROVIDER_DISPLAY_NAME"] in message
    assert "'mixed'" in message and "'idp'" in message


@pytest.mark.parametrize(
    "providers", [[], [_provider()]], ids=["no-provider", "provider-without-mapping"]
)
def test_explicit_idp_mode_without_a_group_mapping_stops_the_start(providers):
    with pytest.raises(ValidationError) as error:
        _config(mode="idp", providers=providers)
    message = str(error.value)
    assert "ACCESS_MANAGEMENT_MODE is 'idp'" in message
    assert "ROLE_MAPPING" in message and "STUDY_PERMISSION_MAPPING" in message
    assert "'mixed'" in message and "'ui'" in message


def test_explicit_idp_mode_starts_with_a_mapping_on_any_provider():
    config = _config(
        mode="idp",
        providers=[_provider(), _provider(PROVIDER_DISPLAY_NAME="Second IdP", **STUDY_MAPPING)],
    )
    assert get_access_management_mode(config) == AccessManagementMode.IDP


def test_explicit_ui_mode_without_mappings_starts():
    # The implicit admin and user manager groups need no mapping.
    assert get_access_management_mode(_config(mode="ui", providers=[_provider()])) == "ui"


@pytest.mark.parametrize("value", ["IDP", "manual"])
def test_unknown_access_management_mode_stops_the_start(value):
    with pytest.raises(ValidationError, match="ACCESS_MANAGEMENT_MODE"):
        _config(mode=value)


@pytest.mark.parametrize(
    "value, is_valid", [(0, False), (-1, False), ("abc", False), (31, False), (1, True), (30, True)]
)
def test_break_glass_days_must_be_a_whole_number_in_range(value, is_valid):
    if is_valid:
        assert _config(ACCESS_BREAK_GLASS_MAX_DAYS=value).ACCESS_BREAK_GLASS_MAX_DAYS == value
    else:
        with pytest.raises(ValidationError, match="ACCESS_BREAK_GLASS_MAX_DAYS"):
            _config(ACCESS_BREAK_GLASS_MAX_DAYS=value)


def test_break_glass_days_default_to_seven():
    assert _config().ACCESS_BREAK_GLASS_MAX_DAYS == 7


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
