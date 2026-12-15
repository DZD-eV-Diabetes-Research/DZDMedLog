"""The OIDC group mappings in the configuration: accepted values, old values, startup errors.

In-process: `Config` objects are built directly, no live server involved.
"""

import pytest
from pydantic import ValidationError

from medlogserver.access.oidc_mapping import MappedRole
from medlogserver.access.roles import GrantScope, RoleKey
from medlogserver.config import Config

pytestmark = pytest.mark.no_live_server

PROVIDER_NAME = "Mapping Test IdP"


def build_config(role_mapping=None, study_permission_mapping=None, **overrides) -> Config:
    provider = {
        "PROVIDER_DISPLAY_NAME": PROVIDER_NAME,
        "CONFIGURATION_ENDPOINT": "https://idp.example.com/.well-known/openid-configuration",
        "CLIENT_ID": "client",
        "CLIENT_SECRET": "secret",
        "ROLE_MAPPING": role_mapping or {},
        "STUDY_PERMISSION_MAPPING": study_permission_mapping or {},
    }
    overrides.setdefault("ADMIN_ROLE_NAME", "medlog-admin")
    overrides.setdefault("USERMANAGER_ROLE_NAME", "medlog-user-manager")
    return Config(
        AUTH_OIDC_PROVIDERS=[provider],
        AUTH_OIDC_TOKEN_STORAGE_SECRET="mapping-test-secret",
        **overrides,
    )


def provider_mapping(config: Config):
    return config.get_oidc_provider_mapping(config.AUTH_OIDC_PROVIDERS[0])


def mapping_warnings(config: Config):
    return [
        warning for warning in config.get_config_deprecation_warnings() if PROVIDER_NAME in warning
    ]


def test_role_mapping_gives_instance_roles_and_study_roles_on_all_studies():
    config = build_config(
        role_mapping={
            "it-admins": ["admin"],
            "coordination": ["study_coordinator", "user_manager"],
            "export-everything": ["exporter"],
        }
    )
    mapping = provider_mapping(config)
    assert mapping.roles_by_group == {
        "it-admins": {MappedRole(RoleKey.ADMIN, GrantScope.INSTANCE)},
        "coordination": {
            MappedRole(RoleKey.STUDY_COORDINATOR, GrantScope.INSTANCE),
            MappedRole(RoleKey.USER_MANAGER, GrantScope.INSTANCE),
        },
        "export-everything": {MappedRole(RoleKey.EXPORTER, GrantScope.ALL_STUDIES)},
    }
    assert mapping_warnings(config) == []


def test_old_role_names_in_the_role_mapping_are_translated_with_a_warning():
    config = build_config(
        role_mapping={"admins": ["medlog-admin"], "managers": ["medlog-user-manager"]}
    )
    assert provider_mapping(config).roles_by_group == {
        "admins": {MappedRole(RoleKey.ADMIN, GrantScope.INSTANCE)},
        "managers": {MappedRole(RoleKey.USER_MANAGER, GrantScope.INSTANCE)},
    }
    warnings = mapping_warnings(config)
    assert len(warnings) == 2
    assert "'admins'" in warnings[0] and "'medlog-admin'" in warnings[0]
    assert "'admin'" in warnings[0]


def test_old_role_names_follow_the_configured_names():
    config = build_config(
        role_mapping={"admins": ["app-admin"]},
        ADMIN_ROLE_NAME="app-admin",
    )
    assert provider_mapping(config).roles_by_group == {
        "admins": {MappedRole(RoleKey.ADMIN, GrantScope.INSTANCE)}
    }
    with pytest.raises(ValidationError, match="unknown role 'medlog-admin'"):
        build_config(role_mapping={"admins": ["medlog-admin"]}, ADMIN_ROLE_NAME="app-admin")


@pytest.mark.parametrize(
    "flags, expected_role",
    [
        (["is_study_viewer"], RoleKey.VIEWER),
        (["is_study_viewer", "is_study_interviewer"], RoleKey.INTERVIEWER),
        (["is_study_interviewer"], RoleKey.INTERVIEWER),
        (["is_study_admin", "is_study_viewer"], RoleKey.STUDY_ADMIN),
    ],
)
def test_old_study_flags_become_the_role_of_the_highest_flag(flags, expected_role):
    config = build_config(study_permission_mapping={"study-one": {"group": flags}})
    assert provider_mapping(config).study_roles_by_reference == {
        "study-one": {"group": {expected_role}}
    }
    [warning] = mapping_warnings(config)
    assert "'study-one'" in warning and "'group'" in warning and f"'{expected_role}'" in warning


def test_study_mapping_takes_study_role_keys_without_warning():
    config = build_config(
        study_permission_mapping={
            "study-one": {"exporters": ["exporter"], "leads": ["study_admin", "exporter"]},
        }
    )
    assert provider_mapping(config).study_roles_by_reference == {
        "study-one": {
            "exporters": {RoleKey.EXPORTER},
            "leads": {RoleKey.STUDY_ADMIN, RoleKey.EXPORTER},
        }
    }
    assert mapping_warnings(config) == []


@pytest.mark.parametrize(
    "role_mapping, study_permission_mapping, expected_parts",
    [
        ({"group-a": ["superuser"]}, None, ["ROLE_MAPPING", "'group-a'", "'superuser'"]),
        ({"group-b": ["is_study_admin"]}, None, ["ROLE_MAPPING", "'group-b'", "'is_study_admin'"]),
        (
            None,
            {"study-one": {"group-c": ["is_study_exporter"]}},
            ["STUDY_PERMISSION_MAPPING", "'study-one'", "'group-c'", "'is_study_exporter'"],
        ),
        (
            None,
            {"study-one": {"group-d": ["admin"]}},
            ["STUDY_PERMISSION_MAPPING", "'study-one'", "'group-d'", "instance role 'admin'"],
        ),
        (
            None,
            {"study-one": {"group-e": ["medlog-admin"]}},
            ["STUDY_PERMISSION_MAPPING", "'group-e'", "'medlog-admin'"],
        ),
    ],
)
def test_mapping_value_that_names_no_fitting_role_stops_the_start(
    role_mapping, study_permission_mapping, expected_parts
):
    with pytest.raises(ValidationError) as error:
        build_config(role_mapping=role_mapping, study_permission_mapping=study_permission_mapping)
    message = str(error.value)
    for part in [f"'{PROVIDER_NAME}'", *expected_parts]:
        assert part in message, message


def test_implicit_groups_are_the_configured_old_role_names_and_not_the_role_keys():
    mapping = provider_mapping(build_config())
    assert mapping.implicit_roles_by_group == {
        "medlog-admin": RoleKey.ADMIN,
        "medlog-user-manager": RoleKey.USER_MANAGER,
    }
    assert not mapping.has_explicit_mapping()
    renamed = provider_mapping(build_config(ADMIN_ROLE_NAME="it-admin"))
    assert renamed.implicit_roles_by_group["it-admin"] == RoleKey.ADMIN
    assert "admin" not in renamed.implicit_roles_by_group


def test_dev_mock_users_include_an_oidc_admin_and_the_refused_bootstrap_name():
    import pathlib

    import yaml

    dev_users_file = pathlib.Path(__file__).parent.parent / "medlogserver/_dev/oidc_testusers.yaml"
    users = yaml.safe_load(dev_users_file.read_text())["users"]
    for user in users:
        userinfo = user["userinfo"]
        assert user["sub"] and userinfo["name"] and userinfo["email"], user
        assert isinstance(userinfo["groups"], list), user
    # The dev scripts map the group `medlog-admins` to the admin role.
    assert "medlog-admins" in next(
        user["userinfo"]["groups"] for user in users if user["sub"] == "oidcadmin"
    )
    # Exactly one mock user carries the local administrator's name, as the refusal case.
    assert [user["sub"] for user in users if user["userinfo"]["name"] == "admin"] == ["admin"]
