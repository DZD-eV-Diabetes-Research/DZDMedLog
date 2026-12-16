"""Tests for the per-study OIDC hint fields `oidc_managed_permissions` and
`is_oidc_permission_managed` (issue #344, reworked in #426).

The backend does not enforce anything here: it tells the web client which study roles an OIDC
mapping gives on a study, so the client can mark the study as managed by the identity
provider. The global flag follows the access management mode (`tests_access_mode.py`).

The values come from the translated STUDY_PERMISSION_MAPPING the login sync applies: a study
is referenced by its key or, in the old form, by its exact display name, and the values are
study role keys, with the old flags translated.

Config objects are built directly, no live server and no database involved.
"""

import datetime
import uuid

import pytest

from medlogserver.config import Config
from medlogserver.model import study as study_model
from medlogserver.model.study import Study, StudyApiRead

pytestmark = pytest.mark.no_live_server

pytestmark = pytest.mark.no_live_server


def _provider(**overrides) -> dict:
    """A minimally valid OIDC provider config, with the mapping under test patched in."""
    provider = {
        "PROVIDER_DISPLAY_NAME": overrides.pop("PROVIDER_DISPLAY_NAME", "TestProvider"),
        "CONFIGURATION_ENDPOINT": "https://idp.example.com/.well-known/openid-configuration",
        "CLIENT_ID": "test-client-id",
        "CLIENT_SECRET": "test-client-secret",
        "ROLE_MAPPING": {},
        "STUDY_PERMISSION_MAPPING": {},
    }
    provider.update(overrides)
    return provider


def build_config(**overrides) -> Config:
    """Build a Config with the OIDC settings under test passed explicitly.

    Constructor arguments outrank every environment source in pydantic-settings, so the
    test environment's own OIDC provider (set up by conftest for the live suite) does not
    leak into these cases. AUTH_OIDC_TOKEN_STORAGE_SECRET is always supplied because
    Config refuses a configured provider list without it.
    """
    overrides.setdefault("AUTH_OIDC_PROVIDERS", [])
    overrides.setdefault("AUTH_OIDC_TOKEN_STORAGE_SECRET", "test-storage-secret")
    overrides.setdefault("ACCESS_MANAGEMENT_MODE", "mixed")
    return Config(**overrides)


def _config_with_study_mapping(study_permission_mapping: dict) -> Config:
    return build_config(
        AUTH_OIDC_PROVIDERS=[_provider(STUDY_PERMISSION_MAPPING=study_permission_mapping)]
    )


def _read_study(config: Config, monkeypatch, key: str, display_name: str) -> StudyApiRead:
    """The study as the API returns it, with `config` as the server configuration."""
    monkeypatch.setattr(study_model, "config", config)
    study = Study(
        id=uuid.uuid4(),
        key=key,
        display_name=display_name,
        created_at=datetime.datetime.now(tz=datetime.timezone.utc),
    )
    return StudyApiRead.from_study(study)


def test_study_mapped_by_key_reports_its_role_keys(monkeypatch):
    config = _config_with_study_mapping(
        {
            "my-study": {
                "idp-interviewers": ["interviewer"],
                "idp-exporters": ["exporter"],
            }
        }
    )
    study = _read_study(config, monkeypatch, key="my-study", display_name="My Study")
    assert study.oidc_managed_permissions == ["exporter", "interviewer"]
    assert study.is_oidc_permission_managed is True


def test_study_mapped_by_display_name_reports_its_role_keys(monkeypatch):
    config = _config_with_study_mapping({"My Study": {"idp-admins": ["study_admin"]}})
    study = _read_study(config, monkeypatch, key="my-study", display_name="My Study")
    assert study.oidc_managed_permissions == ["study_admin"]
    assert study.is_oidc_permission_managed is True


def test_study_mapped_in_the_deprecated_form_reports_the_translated_role_keys(monkeypatch):
    """Display name and old flags: the flags of one group become the role of the highest."""
    config = _config_with_study_mapping(
        {
            "My Study": {
                "idp-interviewers": ["is_study_viewer", "is_study_interviewer"],
                "idp-admins": ["is_study_admin"],
            }
        }
    )
    study = _read_study(config, monkeypatch, key="my-study", display_name="My Study")
    assert study.oidc_managed_permissions == ["interviewer", "study_admin"]
    assert study.is_oidc_permission_managed is True


def test_study_not_referenced_by_any_mapping_is_not_managed(monkeypatch):
    config = _config_with_study_mapping({"other-study": {"idp-viewers": ["viewer"]}})
    study = _read_study(config, monkeypatch, key="my-study", display_name="My Study")
    assert study.oidc_managed_permissions == []
    assert study.is_oidc_permission_managed is False


def test_managed_roles_are_the_sorted_union_across_providers_and_references():
    """One provider names the study by key, the other by display name; both count, as in
    the sync."""
    config = build_config(
        AUTH_OIDC_PROVIDERS=[
            _provider(
                PROVIDER_DISPLAY_NAME="ProviderOne",
                STUDY_PERMISSION_MAPPING={"my-study": {"idp-viewers": ["viewer"]}},
            ),
            _provider(
                PROVIDER_DISPLAY_NAME="ProviderTwo",
                STUDY_PERMISSION_MAPPING={
                    "My Study": {"idp-study-admins": ["is_study_admin"]},
                    "other-study": {"idp-exporters": ["exporter"]},
                },
            ),
        ]
    )
    assert config.get_oidc_managed_study_roles("my-study", "My Study") == [
        "study_admin",
        "viewer",
    ]


def test_study_mapped_by_key_stays_managed_after_a_rename():
    config = _config_with_study_mapping({"my-study": {"idp-viewers": ["viewer"]}})
    assert config.get_oidc_managed_study_roles("my-study", "My Study (renamed)") == ["viewer"]


def test_study_mapped_by_display_name_is_no_longer_managed_after_a_rename():
    """The old form matches the display name exactly, as the sync does. This is the case the
    client is supposed to warn about before a rename."""
    config = _config_with_study_mapping({"My Study": {"idp-viewers": ["viewer"]}})
    assert config.get_oidc_managed_study_roles("my-study", "My Study ") == []
    assert config.get_oidc_managed_study_roles("my-study", "my study") == []
    assert config.get_oidc_managed_study_roles("my-study", "My Study (renamed)") == []


def test_no_study_is_managed_without_any_oidc_provider():
    config = build_config()
    assert config.get_oidc_managed_study_roles("my-study", "My Study") == []
