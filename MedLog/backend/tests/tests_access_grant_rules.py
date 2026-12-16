"""Grant rules that need a controlled set of administrators or another access management mode.

See `access_instance.py` for why these run in-process.
"""

import datetime

import pytest

from access_instance import Instance, assert_reason, utc_now
from isolated_db import isolated_database, isolated_db  # noqa: F401
from medlogserver.access.grants import assert_expiry_fits_source
from medlogserver.access.mode import AccessManagementMode

pytestmark = pytest.mark.no_live_server



@pytest.fixture
def sqlite_database(request, tmp_path, monkeypatch):
    """One SQLite variant: these rules do not depend on the database."""
    with isolated_database("sqlite_fk_on", request, tmp_path, monkeypatch) as sqlite_database:
        yield sqlite_database


# ── the last administrator ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "other_admin, expiring_grant_allowed",
    [
        ("none", False),
        ("permanent", True),
        ("legacy_grant", True),
        ("deactivated_permanent", False),
        ("expiring", False),
    ],
)
def test_admin_grant_with_expiry_needs_another_permanent_admin(
    sqlite_database, monkeypatch, other_admin, expiring_grant_allowed
):
    instance = Instance(monkeypatch)
    instance.add_user("caller")
    instance.add_user("target")
    instance.grant("caller", "admin", expires_at=utc_now() + datetime.timedelta(days=3))
    if other_admin == "permanent":
        instance.add_user("other")
        instance.grant("other", "admin")
    elif other_admin == "legacy_grant":
        instance.add_user("other")
        instance.grant("other", "admin", source="legacy")
    elif other_admin == "deactivated_permanent":
        instance.add_user("other", deactivated=True)
        instance.grant("other", "admin")
    elif other_admin == "expiring":
        instance.add_user("other")
        instance.grant("other", "admin", expires_at=utc_now() + datetime.timedelta(days=30))

    grants_before = instance.grant_ids()
    expiring = instance.post_grant(
        "caller", "target", "admin", expires_at=utc_now() + datetime.timedelta(days=2)
    )
    if expiring_grant_allowed:
        assert expiring.status_code == 201, expiring.text
    else:
        assert_reason(expiring, 409, "last_admin")
        assert instance.grant_ids() == grants_before
        assert instance.audit_events() == []
        assert instance.post_grant("caller", "target", "admin").status_code == 201


@pytest.mark.parametrize(
    "other_admin, revocable",
    [
        ("none", False),
        ("deactivated", False),
        ("expired", False),
        ("expiring", False),
        ("permanent", True),
        ("legacy_grant", True),
        ("own_config_grant", True),
    ],
)
def test_last_permanent_admin_can_not_give_up_the_admin_role(
    sqlite_database, monkeypatch, other_admin, revocable
):
    instance = Instance(monkeypatch)
    instance.add_user("last-admin")
    grant_id = instance.grant("last-admin", "admin")
    now = utc_now()
    if other_admin == "deactivated":
        instance.add_user("other", deactivated=True)
        instance.grant("other", "admin")
    elif other_admin == "expired":
        instance.add_user("other")
        instance.grant("other", "admin", expires_at=now - datetime.timedelta(hours=1))
    elif other_admin == "expiring":
        instance.add_user("other")
        instance.grant("other", "admin", expires_at=now + datetime.timedelta(days=30))
    elif other_admin == "permanent":
        instance.add_user("other")
        instance.grant("other", "admin")
    elif other_admin == "legacy_grant":
        instance.add_user("other")
        instance.grant("other", "admin", source="legacy")
    elif other_admin == "own_config_grant":
        instance.grant("last-admin", "admin", source="config")

    response = instance.delete_grant("last-admin", grant_id)
    if revocable:
        assert response.status_code == 204, response.text
        assert [event.action for event in instance.audit_events()] == ["grant_revoked"]
    else:
        assert_reason(response, 409, "last_admin")
        assert grant_id in instance.grant_ids()
        assert instance.audit_events() == []


def test_admin_grant_of_a_deactivated_account_can_be_revoked(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("admin")
    instance.grant("admin", "admin")
    instance.add_user("former", deactivated=True)
    grant_id = instance.grant("former", "admin")
    assert instance.delete_grant("admin", grant_id).status_code == 204


@pytest.mark.parametrize(
    "revoked, revocable", [("grant_of_the_other_admin", True), ("own_grant", False)]
)
def test_admin_grants_with_an_end_count_when_no_admin_without_end_exists(
    sqlite_database, monkeypatch, revoked, revocable
):
    """Every administrator holds an emergency grant: one of them may still be revoked, but
    not the last admin grant of any kind."""
    instance = Instance(monkeypatch)
    in_two_days = utc_now() + datetime.timedelta(days=2)
    instance.add_user("caller")
    own_grant = instance.grant("caller", "admin", expires_at=in_two_days)
    if revoked == "grant_of_the_other_admin":
        instance.add_user("other")
        grant_id = instance.grant("other", "admin", expires_at=in_two_days)
    else:
        grant_id = own_grant

    response = instance.delete_grant("caller", grant_id)

    if revocable:
        assert response.status_code == 204, response.text
        assert grant_id not in instance.grant_ids()
    else:
        assert_reason(response, 409, "last_admin")
        assert grant_id in instance.grant_ids()


def test_granting_a_role_that_a_concurrent_request_just_granted_answers_409(
    isolated_db, monkeypatch
):
    from medlogserver.db.access_grant import AccessGrantCRUD

    instance = Instance(monkeypatch)
    instance.add_user("admin")
    instance.grant("admin", "admin")
    instance.add_user("target")
    existing = instance.grant("target", "exporter", scope="all_studies")

    async def found_nothing_yet(self, *args, **kwargs):
        # the other request commits between this request's check and its insert
        return None

    monkeypatch.setattr(AccessGrantCRUD, "find_same_grant", found_nothing_yet)
    response = instance.post_grant("admin", "target", "exporter", scope="all_studies")

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Dieses Recht ist bereits manuell vergeben."
    assert len(instance.grant_ids()) == 2, "the admin grant and the existing one"
    assert existing in instance.grant_ids()
    assert instance.audit_events() == []


def test_revoking_a_missing_or_hidden_grant_answers_the_same_404(sqlite_database, monkeypatch):
    import uuid

    instance = Instance(monkeypatch)
    instance.add_study()
    instance.add_user("study-admin")
    instance.grant("study-admin", "study_admin", scope="study")
    instance.add_user("other")
    instance_grant = instance.grant("other", "user_manager")

    missing = instance.delete_grant("study-admin", uuid.uuid4())
    hidden = instance.delete_grant("study-admin", instance_grant)

    assert missing.status_code == hidden.status_code == 404
    assert missing.json() == hidden.json() == {"detail": "Dieses Recht gibt es nicht (mehr)."}
    assert instance_grant in instance.grant_ids()


# ── identity provider mode ────────────────────────────────────────────────────


def _idp_instance(monkeypatch, mode=AccessManagementMode.IDP) -> Instance:
    instance = Instance(monkeypatch, mode)
    instance.add_study()
    for name in ("admin", "study-admin", "user-manager", "coordinator", "target"):
        instance.add_user(name)
    instance.grant("admin", "admin")
    instance.grant("study-admin", "study_admin", scope="study")
    instance.grant("user-manager", "user_manager")
    instance.grant("coordinator", "study_coordinator")
    return instance


@pytest.mark.parametrize("caller", ["study-admin", "user-manager", "coordinator"])
def test_manual_grants_are_refused_in_idp_mode_for_everyone_but_admins(
    sqlite_database, monkeypatch, caller
):
    instance = _idp_instance(monkeypatch)
    in_two_days = utc_now() + datetime.timedelta(days=2)
    for extra in ({}, {"reason": "Notfall", "expires_at": in_two_days}):
        response = instance.post_grant(caller, "target", "viewer", scope="study", **extra)
        assert_reason(response, 409, "managed_by_idp")
    assert instance.audit_events() == []


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"reason": "Notfall"},
        {"expires_at": "in_two_days"},
        {"reason": "  ", "expires_at": "in_two_days"},
        {"reason": "Notfall", "expires_at": "beyond_seven_days"},
    ],
)
def test_emergency_grant_needs_a_reason_and_an_end_within_seven_days(
    sqlite_database, monkeypatch, extra
):
    instance = _idp_instance(monkeypatch)
    ends = {
        "in_two_days": utc_now() + datetime.timedelta(days=2),
        "beyond_seven_days": utc_now() + datetime.timedelta(days=7, hours=1),
    }
    extra = {key: ends.get(value, value) for key, value in extra.items()}
    response = instance.post_grant("admin", "target", "admin", **extra)
    assert_reason(response, 409, "managed_by_idp")
    assert "7 Tagen" in response.json()["detail"]


def test_admin_gives_an_emergency_grant_in_idp_mode(sqlite_database, monkeypatch):
    instance = _idp_instance(monkeypatch)
    response = instance.post_grant(
        "admin",
        "target",
        "admin",
        reason="Notfallzugang",
        expires_at=utc_now() + datetime.timedelta(days=7, minutes=-1),
    )
    assert response.status_code == 201, response.text
    assert response.json()["source"] == "manual"
    assert response.json()["reason"] == "Notfallzugang"
    (event,) = instance.audit_events()
    assert event.action == "grant_created"
    assert event.details["break_glass"] is True


@pytest.mark.parametrize("days_ahead, is_allowed", [(2 - 1 / 1440, True), (2 + 1 / 24, False)])
def test_break_glass_limit_follows_the_configured_days(
    sqlite_database, monkeypatch, days_ahead, is_allowed
):
    monkeypatch.setenv("ACCESS_BREAK_GLASS_MAX_DAYS", "2")
    instance = _idp_instance(monkeypatch)
    response = instance.post_grant(
        "admin",
        "target",
        "admin",
        reason="Notfallzugang",
        expires_at=utc_now() + datetime.timedelta(days=days_ahead),
    )
    if is_allowed:
        assert response.status_code == 201, response.text
        assert instance.audit_events()[0].details["break_glass"] is True
    else:
        assert_reason(response, 409, "managed_by_idp")
        assert "2 Tagen" in response.json()["detail"]
        assert instance.audit_events() == []


@pytest.mark.parametrize("mode", [AccessManagementMode.MIXED, AccessManagementMode.UI])
def test_study_admin_grants_in_mixed_and_ui_mode(sqlite_database, monkeypatch, mode):
    instance = _idp_instance(monkeypatch, mode)
    response = instance.post_grant("study-admin", "target", "viewer", scope="study")
    assert response.status_code == 201, response.text
    assert "break_glass" not in instance.audit_events()[0].details


def test_study_without_view_answers_404_before_the_mode_is_checked(sqlite_database, monkeypatch):
    instance = _idp_instance(monkeypatch)
    instance.add_user("nobody")
    response = instance.post_grant("nobody", "target", "viewer", scope="study")
    assert response.status_code == 404


def test_manual_grants_stay_revocable_in_idp_mode(sqlite_database, monkeypatch):
    instance = _idp_instance(monkeypatch)
    manual = instance.grant("target", "viewer", scope="study")
    from_idp = instance.grant("target", "interviewer", scope="study", source="oidc:idp")
    assert instance.delete_grant("study-admin", manual).status_code == 204
    assert_reason(instance.delete_grant("admin", from_idp), 409, "managed_by_idp")


# ── expiry and transactions ───────────────────────────────────────────────────


@pytest.mark.parametrize("source", ["config", "oidc:idp", "provisioning", "legacy"])
def test_expiry_is_accepted_only_on_manual_grants(source):
    from fastapi import HTTPException

    now = utc_now()
    in_a_day = now + datetime.timedelta(days=1)
    assert_expiry_fits_source("manual", in_a_day, now)
    assert_expiry_fits_source(source, None, now)
    with pytest.raises(HTTPException) as refusal:
        assert_expiry_fits_source(source, in_a_day, now)
    assert refusal.value.status_code == 422
