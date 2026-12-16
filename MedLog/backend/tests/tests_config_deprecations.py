"""Deprecated settings keep working, say what replaces them, and come through one list.

Unit tests on `Config`. Every Config passes AUTH_OIDC_PROVIDERS explicitly (or through its own
environment variable), so the live suite's provider in `os.environ` does not leak in.
"""

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from medlogserver.config import OLD_OIDC_CLAIM_SETTING_NAMES, Config
from medlogserver.model.user_info_oidc import UserInfoOidc

pytestmark = pytest.mark.no_live_server

REPO_ROOT = Path(__file__).parent.parent.parent.parent


def provider(**settings) -> dict:
    return {
        "PROVIDER_DISPLAY_NAME": "Claim IdP",
        "CONFIGURATION_ENDPOINT": "https://idp.example.com/.well-known/openid-configuration",
        "CLIENT_ID": "medlog",
        "CLIENT_SECRET": "secret",
        **settings,
    }


def config(providers=(), **settings) -> Config:
    return Config(
        AUTH_OIDC_PROVIDERS=list(providers),
        AUTH_OIDC_TOKEN_STORAGE_SECRET="test-storage-secret",
        ACCESS_MANAGEMENT_MODE=settings.pop("ACCESS_MANAGEMENT_MODE", None),
        DISABLE_UI_PERMISSION_MANAGEMENT=settings.pop("DISABLE_UI_PERMISSION_MANAGEMENT", None),
        **settings,
    )


def claim_warnings(configuration: Config) -> list:
    return [
        warning
        for warning in configuration.get_config_deprecation_warnings()
        if "_ATTRIBUTE" in warning
    ]


@pytest.mark.parametrize(
    "old_names",
    [[old_name] for old_name in OLD_OIDC_CLAIM_SETTING_NAMES]
    + [list(OLD_OIDC_CLAIM_SETTING_NAMES)],
    ids=[*OLD_OIDC_CLAIM_SETTING_NAMES, "all-four"],
)
def test_old_claim_setting_names_still_work_with_a_warning(old_names):
    custom_claims = {
        "USER_NAME_ATTRIBUTE": "login",
        "USER_DISPLAY_NAME_ATTRIBUTE": "full_name",
        "USER_MAIL_ATTRIBUTE": "mail_address",
        "USER_GROUPS_ATTRIBUTE": "memberships",
    }
    configuration = config([provider(**{name: custom_claims[name] for name in old_names})])
    [provider_config] = configuration.AUTH_OIDC_PROVIDERS
    for old_name in old_names:
        assert (
            getattr(provider_config, OLD_OIDC_CLAIM_SETTING_NAMES[old_name])
            == (custom_claims[old_name])
        )
    warnings = claim_warnings(configuration)
    assert len(warnings) == len(old_names)
    for old_name, warning in zip(old_names, warnings):
        assert "Claim IdP" in warning and old_name in warning
        assert OLD_OIDC_CLAIM_SETTING_NAMES[old_name] in warning

    if len(old_names) == 4:
        userinfo = UserInfoOidc.from_raw_userinfo(
            {
                "sub": "someone",
                "login": "jdoe",
                "full_name": "Jane Doe",
                "mail_address": "jdoe@example.com",
                "memberships": ["a"],
            },
            provider_config,
        )
        assert (userinfo.preferred_username, userinfo.name, userinfo.email, userinfo.groups) == (
            "jdoe",
            "Jane Doe",
            "jdoe@example.com",
            ["a"],
        )


def test_conflicting_old_and_new_claim_settings_stop_the_start():
    same = config([provider(USER_GROUPS_ATTRIBUTE="roles", USER_GROUPS_CLAIM="roles")])
    assert same.AUTH_OIDC_PROVIDERS[0].USER_GROUPS_CLAIM == "roles"
    assert len(claim_warnings(same)) == 1
    with pytest.raises(ValidationError) as error:
        config([provider(USER_GROUPS_ATTRIBUTE="roles", USER_GROUPS_CLAIM="groups")])
    message = str(error.value)
    assert "Claim IdP" in message
    assert "USER_GROUPS_ATTRIBUTE" in message and "USER_GROUPS_CLAIM" in message


def test_old_claim_setting_names_work_in_any_case_like_every_provider_setting():
    configuration = config([provider(user_name_attribute="login")])
    assert configuration.AUTH_OIDC_PROVIDERS[0].USER_NAME_CLAIM == "login"
    [warning] = [
        warning
        for warning in configuration.get_config_deprecation_warnings()
        if "user_name_attribute" in warning
    ]
    assert "Claim IdP" in warning and "USER_NAME_CLAIM" in warning

    same = config([provider(User_Groups_Attribute="roles", user_groups_claim="roles")])
    assert same.AUTH_OIDC_PROVIDERS[0].USER_GROUPS_CLAIM == "roles"
    with pytest.raises(ValidationError) as error:
        config([provider(user_groups_attribute="roles", user_groups_claim="groups")])
    message = str(error.value)
    assert "user_groups_attribute" in message and "user_groups_claim" in message


@pytest.mark.parametrize(
    "file_name, is_warned",
    [
        ("AUTH_OIDC_PROVIDERS__0__USER_GROUPS_ATTRIBUTE", True),
        ("AUTH_OIDC_PROVIDERS__0__USER_GROUPS_CLAIM", False),
    ],
)
def test_old_claim_setting_names_are_read_from_indexed_secret_files(
    tmp_path, monkeypatch, file_name, is_warned
):
    monkeypatch.setenv("MEDLOG_SECRETS_DIR", str(tmp_path))
    (tmp_path / file_name).write_text("roles\n", encoding="utf-8")
    monkeypatch.setenv("AUTH_OIDC_PROVIDERS", json.dumps([provider()]))
    monkeypatch.setenv("AUTH_OIDC_TOKEN_STORAGE_SECRET", "test-storage-secret")
    configuration = Config()
    assert configuration.AUTH_OIDC_PROVIDERS[0].USER_GROUPS_CLAIM == "roles"
    assert bool(claim_warnings(configuration)) is is_warned


@pytest.mark.parametrize(
    "settings, expected_parts",
    [
        (dict(ADMIN_ROLE_NAME="app-admin"), ["ADMIN_ROLE_NAME", '{"app-admin": ["admin"]}']),
        (
            dict(USERMANAGER_ROLE_NAME="user-admin"),
            ["USERMANAGER_ROLE_NAME", '{"user-admin": ["user_manager"]}'],
        ),
        (dict(), []),
    ],
    ids=["admin-role-name", "user-manager-role-name", "defaults"],
)
def test_explicit_old_role_names_say_how_to_map_the_group_instead(settings, expected_parts):
    warnings = [
        warning
        for warning in config(**settings).get_config_deprecation_warnings()
        if "ROLE_NAME" in warning
    ]
    if not expected_parts:
        assert warnings == []
        return
    [warning] = warnings
    for part in expected_parts:
        assert part in warning
    assert "ROLE_MAPPING" in warning


def test_deprecation_warnings_of_all_kinds_come_through_one_list():
    configuration = config(
        [
            provider(USER_NAME_ATTRIBUTE="name", ROLE_MAPPING={"admins": ["medlog-admin"]}),
            provider(
                PROVIDER_DISPLAY_NAME="Second IdP",
                USER_GROUPS_ATTRIBUTE="roles",
                STUDY_PERMISSION_MAPPING={"study-key": {"staff": ["is_study_interviewer"]}},
            ),
        ],
        SERVER_PROTOCOL="https",
        SERVER_HOSTNAME="medlog.example.com",
        DISABLE_UI_PERMISSION_MANAGEMENT=True,
        ACCESS_MANAGEMENT_MODE=None,
    )
    warnings = configuration.get_config_deprecation_warnings()
    assert len(warnings) == len(set(warnings))
    assert any("SERVER_HOSTNAME" in warning or "PUBLIC_URL" in warning for warning in warnings)
    assert any("DISABLE_UI_PERMISSION_MANAGEMENT" in warning for warning in warnings)
    assert any(
        "'Claim IdP'" in warning and "USER_NAME_ATTRIBUTE" in warning for warning in warnings
    )
    assert any(
        "'Second IdP'" in warning and "USER_GROUPS_ATTRIBUTE" in warning for warning in warnings
    )
    assert any("medlog-admin" in warning for warning in warnings)
    assert any("is_study_interviewer" in warning for warning in warnings)


def test_configuration_with_current_names_has_no_deprecation_warnings():
    configuration = config(
        [
            provider(
                USER_NAME_CLAIM="name",
                USER_GROUPS_CLAIM="groups",
                ROLE_MAPPING={"admins": ["admin"]},
                STUDY_PERMISSION_MAPPING={"study-key": {"staff": ["interviewer"]}},
            ),
            provider(PROVIDER_DISPLAY_NAME="Second IdP", USER_MAIL_CLAIM="mail"),
        ],
        ACCESS_MANAGEMENT_MODE="mixed",
        PUBLIC_URL="https://medlog.example.com",
    )
    assert configuration.get_config_deprecation_warnings() == []


@pytest.mark.parametrize(
    "script",
    [
        "run_dev_backend_server_with_oidc.sh",
        "run_dev_backend_server_with_oidc_on_postgres.sh",
    ],
)
def test_dev_scripts_configure_oidc_without_deprecated_settings(script):
    text = (REPO_ROOT / script).read_text(encoding="utf-8")
    providers_json = re.search(r"AUTH_OIDC_PROVIDERS=\$\(cat <<'EOF'\n(.*?)\nEOF", text, re.S)
    assert providers_json, f"no AUTH_OIDC_PROVIDERS heredoc found in {script}"
    providers = json.loads(providers_json.group(1))
    configuration = config(providers, PUBLIC_URL="http://localhost:8888")
    assert configuration.get_config_deprecation_warnings() == []
    first_mapping = configuration.get_oidc_provider_mapping(configuration.AUTH_OIDC_PROVIDERS[0])
    assert [mapped.role for mapped in first_mapping.roles_by_group["medlog-admins"]] == ["admin"]


@pytest.mark.parametrize("enabled", [True, False, None], ids=["true", "false", "unset"])
def test_providers_count_whether_or_not_they_are_marked_enabled(enabled):
    """`ENABLED` only narrows the CORS origins, never the mapping. The live suite's provider
    has no `ENABLED` key and its logins work, see
    `tests_oidc_mapping.py::test_oidc_provider_without_enabled_flag_keeps_working`."""
    settings = {} if enabled is None else {"ENABLED": enabled}
    configuration = config([provider(ROLE_MAPPING={"admins": ["admin"]}, **settings)])
    assert configuration.resolve_access_management_mode() == "mixed"
    mapping = configuration.get_oidc_provider_mapping(configuration.AUTH_OIDC_PROVIDERS[0])
    assert [mapped.role for mapped in mapping.roles_by_group["admins"]] == ["admin"]
    with pytest.raises(ValidationError, match="superuser"):
        config([provider(ROLE_MAPPING={"admins": ["superuser"]}, **settings)])


def test_configuration_reference_lists_every_current_setting():
    reference = (REPO_ROOT / "docs/configuration.md").read_text(encoding="utf-8")
    for name in Config.model_fields:
        assert f"## `{name}`" in reference, f"docs/configuration.md lacks {name}"
    for name in Config.OpenIDConnectProvider.model_fields:
        assert f"`AUTH_OIDC_PROVIDERS[*].{name}`" in reference or f"`{name}`" in reference, (
            f"docs/configuration.md lacks the provider setting {name}"
        )
    for old_name in OLD_OIDC_CLAIM_SETTING_NAMES:
        assert f"## `{old_name}`" not in reference and f".{old_name}`" not in reference
