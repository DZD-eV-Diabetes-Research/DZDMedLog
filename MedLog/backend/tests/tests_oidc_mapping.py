"""Rights from the groups of an OpenID Connect provider, against the live server and the OIDC mock.

The test provider (see `conftest._start_oidc_mock`) maps
* the group `OIDC_TEST_ROLE_GROUP` to the old role name `medlog-admin` (translated to `admin`),
* the group `OIDC_TEST_ALL_STUDIES_GROUP` to `viewer` on all studies,
* on the study `OIDC_TEST_STUDY_NAME` (referenced by its display name, the old form) the
  interviewer group to `is_study_interviewer` and the study admin group to `is_study_admin`,
* on `OIDC_TEST_NONEXISTENT_STUDY_NAME` the interviewer group to `is_study_interviewer`,
* on the study with key `OIDC_TEST_KEYED_STUDY_KEY` the exporter group to `exporter`,
and creates missing studies from the mapping.

Every login brings the grants with source `oidc:<provider>` in line with the groups; grants of
other sources are never touched.
"""

import os
import uuid
from typing import List, Optional, Set, Tuple

import requests as _requests

from access_test_helpers import list_audit_events
from utils import req, oidc_login_get_token, get_medlogserver_base_url
from statics import (
    ADMIN_USER_NAME,
    OIDC_TEST_PROVIDER_SLUG,
    OIDC_TEST_STUDY_NAME,
    OIDC_TEST_ROLE_GROUP,
    OIDC_TEST_INTERVIEWER_GROUP,
    OIDC_TEST_STUDY_ADMIN_GROUP,
    OIDC_TEST_NONEXISTENT_STUDY_NAME,
    OIDC_TEST_KEYED_STUDY_KEY,
    OIDC_TEST_EXPORTER_GROUP,
    OIDC_TEST_ALL_STUDIES_GROUP,
)

OIDC_SOURCE = f"oidc:{OIDC_TEST_PROVIDER_SLUG}"


def _skip_if_no_oidc():
    if not os.environ.get("OIDC_MOCK_SERVER_URL"):
        print("SKIP: OIDC mock server not running, skipping OIDC mapping tests")
        return True
    return False


def _set_mock_user(sub: str, groups, email_verified: bool = True, display_name: str = None):
    """Store the user at the OIDC mock. `groups` None leaves the groups claim out."""
    userinfo = {
        "name": sub,
        "email": f"{sub}@test.com",
        "email_verified": email_verified,
        "given_name": display_name or sub,
    }
    if groups is not None:
        userinfo["groups"] = groups
    _requests.put(
        f"{os.environ['OIDC_MOCK_SERVER_URL']}/users/{sub}",
        json={"sub": sub, "userinfo": userinfo},
    ).raise_for_status()


def _login(sub: str) -> Tuple[str, str]:
    """Log in through the OIDC mock; the access token and the user id."""
    token = oidc_login_get_token(OIDC_TEST_PROVIDER_SLUG, sub)
    return token, req("api/user/me", access_token=token)["id"]


def _oidc_login_response(provider_slug: str, sub: str):
    """Drive the OIDC flow like oidc_login_get_token, but return the raw response, so a
    refused login can be asserted."""
    session = _requests.Session()
    resp = session.get(
        f"{get_medlogserver_base_url()}/api/auth/oidc/login/{provider_slug}/token",
        allow_redirects=True,
    )
    resp.raise_for_status()
    return session.post(resp.url, data={"sub": sub}, allow_redirects=True)


def _grants(user_id: str, source: Optional[str] = None) -> Set[Tuple[str, str, Optional[str]]]:
    """(role, scope, study id) of the user's stored grants, read as admin."""
    query = {"user_id": user_id}
    if source is not None:
        query["source"] = source
    return {
        (grant["role"], grant["scope"], grant["study_id"])
        for grant in req("api/access/grants", q=query)["items"]
    }


def _grants_by_source(user_id: str) -> Set[Tuple[str, str, Optional[str], str]]:
    return {
        (grant["role"], grant["scope"], grant["study_id"], grant["source"])
        for grant in req("api/access/grants", q={"user_id": user_id})["items"]
    }


def _study_id_by(field: str, value: str) -> Optional[str]:
    """The id of the study whose `field` is `value`, deactivated studies included."""
    page = req("api/study", q={"limit": 10000, "show_deactivated": True})
    return next((study["id"] for study in page["items"] if study[field] == value), None)


def _get_or_create_study(study_name: str) -> str:
    from medlogserver.model.study import StudyCreateAPI

    resp = req(
        "api/study",
        method="post",
        b=StudyCreateAPI(display_name=study_name).model_dump(exclude_unset=True),
        tolerated_error_codes=[409],
    )
    if "id" in resp:
        return resp["id"]
    study_id = _study_id_by("display_name", study_name)
    assert study_id is not None, f"Study '{study_name}' not found after 409"
    return study_id


def _sync_events(user_id: str) -> List[dict]:
    return list_audit_events(action="oidc_sync", target_user_id=uuid.UUID(user_id))


def test_oidc_groups_give_and_take_instance_and_all_studies_roles():
    if _skip_if_no_oidc():
        return
    sub = f"oidc-relogin-{uuid.uuid4().hex[:8]}"
    _set_mock_user(sub, groups=[OIDC_TEST_ROLE_GROUP, OIDC_TEST_ALL_STUDIES_GROUP])
    token, user_id = _login(sub)
    access = req("api/user/me/access", access_token=token)
    assert {(role["role"], role["source"]) for role in access["instance"]["roles"]} == {
        ("admin", OIDC_SOURCE)
    }
    # The admin role acts on all studies too, so it is listed there as well.
    assert ("viewer", OIDC_SOURCE) in {
        (role["role"], role["source"]) for role in access["all_studies"]["roles"]
    }
    assert _grants(user_id, OIDC_SOURCE) == {
        ("admin", "instance", None),
        ("viewer", "all_studies", None),
    }

    # Rights from the identity provider are changed there, not in MedLog.
    [admin_grant_id] = [
        role["grant_id"] for role in access["instance"]["roles"] if role["role"] == "admin"
    ]
    refusal = req(
        f"api/access/grants/{admin_grant_id}", method="delete", tolerated_error_codes=[409]
    )
    assert refusal["reason"] == "managed_by_idp", refusal

    _set_mock_user(sub, groups=[])
    token, _ = _login(sub)
    access = req("api/user/me/access", access_token=token)
    assert access["instance"]["roles"] == []
    assert access["all_studies"]["roles"] == []
    assert _grants(user_id) == set()
    added, removed = _sync_events(user_id)
    # The first login created the account, and the audit log says so once.
    [created] = list_audit_events(action="user_created", target_user_id=uuid.UUID(user_id))
    assert created["actor_kind"] == "oidc_sync"
    assert created["details"]["provider"] == OIDC_TEST_PROVIDER_SLUG
    assert {entry["role"] for entry in added["details"]["added"]} == {"admin", "viewer"}
    assert {entry["role"] for entry in removed["details"]["removed"]} == {"admin", "viewer"}


def test_pre_registered_account_holds_its_rights_from_the_first_oidc_login():
    if _skip_if_no_oidc():
        return
    sub = f"oidc-pre-registered-{uuid.uuid4().hex[:8]}"
    study_id = _get_or_create_study(f"PreRegistration {uuid.uuid4().hex[:8]}")
    pre_registered = req(
        "api/user", method="post", b={"user_name": sub, "expected_auth_source": "oidc"}
    )
    req(
        "api/access/grants",
        method="post",
        b={
            "user_id": pre_registered["id"],
            "role": "interviewer",
            "scope": "study",
            "study_id": study_id,
        },
    )
    _set_mock_user(sub, groups=[])

    token, user_id = _login(sub)

    assert user_id == pre_registered["id"]
    study_roles = req("api/user/me/access", access_token=token)["studies"][study_id]["roles"]
    assert {(role["role"], role["source"]) for role in study_roles} == {
        ("interviewer", "manual")
    }
    # The login used the account, it did not create a second one.
    [created] = list_audit_events(action="user_created", target_user_id=uuid.UUID(user_id))
    assert created["actor_kind"] == "user"


def test_oidc_provider_without_enabled_flag_keeps_working():
    if _skip_if_no_oidc():
        return
    import json

    [provider] = json.loads(os.environ["AUTH_OIDC_PROVIDERS"])
    assert "ENABLED" not in provider, "test setup no longer covers a provider without ENABLED"
    sub = "oidc-without-enabled-flag-user"
    study_id = _get_or_create_study(OIDC_TEST_STUDY_NAME)
    _set_mock_user(sub, groups=[OIDC_TEST_INTERVIEWER_GROUP])
    token, _ = _login(sub)
    study_roles = req("api/user/me/access", access_token=token)["studies"][study_id]["roles"]
    assert ("interviewer", OIDC_SOURCE) in {
        (role["role"], role["source"]) for role in study_roles
    }


def test_study_mapping_gives_the_role_of_each_mapped_group():
    if _skip_if_no_oidc():
        return
    sub = "oidc-study-perm-test-user"
    study_id = _get_or_create_study(OIDC_TEST_STUDY_NAME)
    _set_mock_user(sub, groups=[OIDC_TEST_INTERVIEWER_GROUP, OIDC_TEST_STUDY_ADMIN_GROUP])
    token, user_id = _login(sub)
    assert ("interviewer", "study", study_id) in _grants(user_id, OIDC_SOURCE)
    assert ("study_admin", "study", study_id) in _grants(user_id, OIDC_SOURCE)
    study_access = req(f"api/study/{study_id}/access/me", access_token=token)
    assert "access.manage" in study_access["capabilities"]

    # The same groups again change nothing and write no further audit event.
    events_before = len(_sync_events(user_id))
    _login(sub)
    assert len(_sync_events(user_id)) == events_before


def test_removed_oidc_group_leaves_no_access_to_the_study():
    if _skip_if_no_oidc():
        return
    sub = "oidc-study-perm-revoke-test-user"
    study_id = _get_or_create_study(OIDC_TEST_STUDY_NAME)
    _set_mock_user(sub, groups=[OIDC_TEST_INTERVIEWER_GROUP, OIDC_TEST_STUDY_ADMIN_GROUP])
    _, user_id = _login(sub)

    # Leaving one group takes only the role of that group away.
    _set_mock_user(sub, groups=[OIDC_TEST_INTERVIEWER_GROUP])
    _login(sub)
    study_grants = {grant for grant in _grants(user_id) if grant[2] == study_id}
    assert study_grants == {("interviewer", "study", study_id)}

    # Leaving the last group leaves nothing behind, no viewer rights either.
    _set_mock_user(sub, groups=[])
    token, _ = _login(sub)
    assert {grant for grant in _grants(user_id) if grant[2] == study_id} == set()
    assert study_id not in req("api/user/me/access", access_token=token)["studies"]
    response = _requests.get(
        f"{get_medlogserver_base_url()}/api/study/{study_id}/access/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 404, response.text

    [last_event] = _sync_events(user_id)[-1:]
    assert last_event["actor_kind"] == "oidc_sync"
    assert last_event["source"] == OIDC_SOURCE
    assert last_event["details"]["trigger"] == "login"
    assert last_event["details"]["added"] == []
    assert [removed["role"] for removed in last_event["details"]["removed"]] == ["interviewer"]


def test_oidc_login_keeps_manually_assigned_roles():
    if _skip_if_no_oidc():
        return
    sub = "oidc-perm-source-test-user-a"
    study_id = _get_or_create_study(OIDC_TEST_STUDY_NAME)
    _set_mock_user(sub, groups=[OIDC_TEST_INTERVIEWER_GROUP, OIDC_TEST_ROLE_GROUP])
    _, user_id = _login(sub)

    # Manual grants next to the provider's: the same role on the same study, another role,
    # and an instance role.
    for body in (
        {"role": "interviewer", "scope": "study", "study_id": study_id},
        {"role": "exporter", "scope": "study", "study_id": study_id},
        {"role": "user_manager", "scope": "instance"},
    ):
        req("api/access/grants", method="post", b={"user_id": user_id, **body})

    _set_mock_user(sub, groups=[])
    _login(sub)
    assert _grants_by_source(user_id) == {
        ("interviewer", "study", study_id, "manual"),
        ("exporter", "study", study_id, "manual"),
        ("user_manager", "instance", None, "manual"),
    }


def test_missing_groups_claim_changes_no_rights():
    if _skip_if_no_oidc():
        return
    sub = "oidc-missing-groups-claim-test-user"
    study_id = _get_or_create_study(OIDC_TEST_STUDY_NAME)
    _set_mock_user(sub, groups=[OIDC_TEST_INTERVIEWER_GROUP])
    _, user_id = _login(sub)
    grants_before = _grants(user_id, OIDC_SOURCE)
    assert ("interviewer", "study", study_id) in grants_before

    _set_mock_user(sub, groups=None)
    _login(sub)
    assert _grants(user_id, OIDC_SOURCE) == grants_before


def test_oidc_groups_claim_that_is_not_a_list_grants_nothing():
    if _skip_if_no_oidc():
        return
    sub = "oidc-string-groups-claim-test-user"
    # A single string would match group names character by character or as a substring.
    _set_mock_user(sub, groups=OIDC_TEST_ROLE_GROUP)
    token, user_id = _login(sub)
    assert _grants(user_id) == set()
    assert req("api/user/me/access", access_token=token)["instance"]["roles"] == []


def test_studies_from_the_mapping_are_created_with_the_mapping_key():
    if _skip_if_no_oidc():
        return
    sub = "oidc-auto-create-study-test-user"
    _set_mock_user(sub, groups=[OIDC_TEST_INTERVIEWER_GROUP, OIDC_TEST_EXPORTER_GROUP])
    _, user_id = _login(sub)

    keyed_study_id = _study_id_by("key", OIDC_TEST_KEYED_STUDY_KEY)
    assert keyed_study_id is not None, "the study mapped by key was not created"
    named_study_id = _study_id_by("display_name", OIDC_TEST_NONEXISTENT_STUDY_NAME)
    assert named_study_id is not None, "the study mapped by display name was not created"
    assert _grants(user_id, OIDC_SOURCE) >= {
        ("exporter", "study", keyed_study_id),
        ("interviewer", "study", named_study_id),
    }


def test_study_mapped_by_key_keeps_its_mapping_after_a_rename():
    if _skip_if_no_oidc():
        return
    sub = "oidc-keyed-study-rename-test-user"
    _set_mock_user(sub, groups=[OIDC_TEST_EXPORTER_GROUP])
    _, user_id = _login(sub)
    study_id = _study_id_by("key", OIDC_TEST_KEYED_STUDY_KEY)
    page = req("api/study", q={"limit": 10000, "show_deactivated": True})
    original_name = next(
        study["display_name"] for study in page["items"] if study["id"] == study_id
    )
    req(f"api/study/{study_id}", method="patch", b={"display_name": "Umbenannte OIDC Studie"})
    try:
        _set_mock_user(sub, groups=[])
        _login(sub)
        assert _grants(user_id, OIDC_SOURCE) == set()
        _set_mock_user(sub, groups=[OIDC_TEST_EXPORTER_GROUP])
        _login(sub)
        assert _grants(user_id, OIDC_SOURCE) == {("exporter", "study", study_id)}
    finally:
        req(f"api/study/{study_id}", method="patch", b={"display_name": original_name})


def test_oidc_login_with_the_bootstrap_admin_name_is_refused():
    if _skip_if_no_oidc():
        return
    _set_mock_user(ADMIN_USER_NAME, groups=[OIDC_TEST_ROLE_GROUP])
    response = _oidc_login_response(OIDC_TEST_PROVIDER_SLUG, ADMIN_USER_NAME)
    assert response.status_code == 403, response.text
    assert "Administrationskonto" in response.json()["detail"]


def test_oidc_userinfo_updated_on_relogin_issue_308():
    """Display name and email verification follow the provider at every login."""
    if _skip_if_no_oidc():
        return
    sub = "oidc-userinfo-update-test-user"
    _set_mock_user(sub, groups=[], display_name="Original Display Name")
    token, _ = _login(sub)
    me = req("api/user/me", access_token=token)
    assert me["display_name"] == "Original Display Name"
    assert me["is_email_verified"] is True

    _set_mock_user(sub, groups=[], display_name="Updated Display Name")
    token, _ = _login(sub)
    assert req("api/user/me", access_token=token)["display_name"] == "Updated Display Name"


def test_oidc_email_verified_false_is_respected():
    if _skip_if_no_oidc():
        return
    sub = "oidc-email-unverified-test-user"
    _set_mock_user(sub, groups=[], email_verified=False)
    token, _ = _login(sub)
    assert req("api/user/me", access_token=token)["is_email_verified"] is False

    _set_mock_user(sub, groups=[], email_verified=True)
    token, _ = _login(sub)
    assert req("api/user/me", access_token=token)["is_email_verified"] is True


def test_oidc_mapped_study_reports_its_managed_permissions():
    """A study referenced in STUDY_PERMISSION_MAPPING by its display name and the old flags
    advertises the translated role keys (issue #344); the web client warns before a rename."""
    if _skip_if_no_oidc():
        return
    study_id = _get_or_create_study(OIDC_TEST_STUDY_NAME)
    page = req("api/study", q={"limit": 10000})
    study = next(study for study in page["items"] if study["id"] == study_id)
    assert study["is_oidc_permission_managed"] is True
    assert study["oidc_managed_permissions"] == ["interviewer", "study_admin"]


def test_oidc_login_of_a_deactivated_user_is_refused():
    """Deactivation is a local decision the identity provider knows nothing about."""
    if _skip_if_no_oidc():
        return
    sub = "oidc-deactivated-test-user"
    token = oidc_login_get_token(OIDC_TEST_PROVIDER_SLUG, sub)
    me = req("api/user/me", access_token=token)
    assert me["deactivated"] is False
    deactivated = req(f"api/user/{me['id']}/deactivated", method="put", b={"deactivated": True})
    assert deactivated["deactivated"] is True

    resp = _oidc_login_response(OIDC_TEST_PROVIDER_SLUG, sub)
    assert resp.status_code == 401, resp.text
