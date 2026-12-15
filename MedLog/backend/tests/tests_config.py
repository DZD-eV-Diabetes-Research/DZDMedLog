from typing import List, Dict
import json
import os
from statics import SYSTEM_ANNOUNCEMENTS


from utils import req, dict_must_contain


def test_endpoint_config_version_get():
    """Test GET /api/config/version endpoint"""
    response = req("api/config/version", method="get")

    dict_must_contain(
        response,
        required_keys=["version", "branch"],
        exception_dict_identifier="version response",
    )

    # Verify version format (should be semantic versioning)
    assert isinstance(response["version"], str)
    version_parts = response["version"].split(".")
    print("version_parts", version_parts)
    assert len(version_parts) >= 3, (
        "Version should have at least major.minor.patch format"
    )

    # Verify branch name
    assert isinstance(response["branch"], str)


def test_endpoint_config_branding_get():
    """Test GET /api/config/version endpoint"""
    response = req("api/config/branding", method="get")
    configured_support_email = os.environ.get("BRANDING_SUPPORT_EMAIL_ADDRESS")
    dict_must_contain(
        response,
        required_keys_and_val={"support_email": configured_support_email},
        exception_dict_identifier="version response",
    )

    # Issue #344: the client hides its permission management exactly in `idp` mode. The test
    # environment sets no mode: with the OIDC mock's mappings that is `mixed`, else `ui`.
    expected_disabled = False
    dict_must_contain(
        response,
        required_keys_and_val={"disable_ui_permission_management": expected_disabled},
        exception_dict_identifier="branding response",
    )


def test_endpoint_config_system_announcements():
    """Test GET /api/config/announcements"""
    response_logged_in = req("/api/config/announcements", method="get")
    assert len(SYSTEM_ANNOUNCEMENTS) == len(response_logged_in)

    dict_must_contain(
        response_logged_in[0],
        required_keys=["id", "type", "message"],
        exception_dict_identifier="announcements response",
    )

    response_not_logged_in = req(
        "/api/config/announcements", method="get", suppress_auth=True
    )
    assert len(SYSTEM_ANNOUNCEMENTS) > len(response_not_logged_in)
