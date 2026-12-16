"""Account rules that need a controlled set of administrators, a failing write or idp mode.

See `access_instance.py` for why these run in-process.
"""

import contextlib
import datetime

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.orm import Session
from sqlmodel.ext.asyncio.session import AsyncSession

from access_instance import Instance, assert_reason, utc_now
from isolated_db import isolated_database, isolated_db  # noqa: F401
from medlogserver.access.mode import AccessManagementMode
from medlogserver.model.access_grant import AccessAuditEvent

pytestmark = pytest.mark.no_live_server

OLD_PASSWORD = "old-password-4711"
NEW_PASSWORD = "new-password-4711"


@pytest.fixture
def sqlite_database(request, tmp_path, monkeypatch):
    """One SQLite variant: these rules do not depend on the database."""
    with isolated_database("sqlite_fk_on", request, tmp_path, monkeypatch) as sqlite_database:
        yield sqlite_database


# ── the last administrator ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "other_admin, deactivation_allowed",
    [
        ("none", False),
        ("deactivated_permanent", False),
        ("expired", False),
        ("legacy_grant", True),
        ("permanent", True),
    ],
)
def test_last_permanent_admin_can_not_be_deactivated(
    sqlite_database, monkeypatch, other_admin, deactivation_allowed
):
    instance = Instance(monkeypatch)
    instance.add_user("target")
    instance.grant("target", "admin")
    # The caller is an admin too, but only for two more days: that does not keep an admin.
    instance.add_user("caller")
    instance.grant("caller", "admin", expires_at=utc_now() + datetime.timedelta(days=2))
    if other_admin == "deactivated_permanent":
        instance.add_user("other", deactivated=True)
        instance.grant("other", "admin")
    elif other_admin == "expired":
        instance.add_user("other")
        instance.grant("other", "admin", expires_at=utc_now() - datetime.timedelta(hours=1))
    elif other_admin == "legacy_grant":
        instance.add_user("other")
        instance.grant("other", "admin", source="legacy")
    elif other_admin == "permanent":
        instance.add_user("other")
        instance.grant("other", "admin")

    response = instance.put_deactivated("caller", "target", True)
    if deactivation_allowed:
        assert response.status_code == 200, response.text
        assert instance.stored_user("target").deactivated is True
        assert [event.action for event in instance.audit_events()] == ["user_deactivated"]
    else:
        assert_reason(response, 409, "last_admin")
        assert instance.stored_user("target").deactivated is False
        assert instance.audit_events() == []


# ── one transaction for the change and its audit event ───────────────────────


def _seeded_instance(monkeypatch) -> Instance:
    instance = Instance(monkeypatch)
    instance.add_user("admin")
    instance.grant("admin", "admin")
    instance.add_user("target")
    instance.add_password("target", OLD_PASSWORD)
    return instance


# Each action prepares its request and returns it with a check that nothing changed.
def _create_user(instance: Instance):
    client = instance.as_user("admin", raise_server_exceptions=False)
    return (
        lambda: client.post("/api/user", json={"user_name": "created", "password": NEW_PASSWORD}),
        lambda: instance.stored_user("created") is None,
    )


def _create_grant(instance: Instance):
    client = instance.as_user("admin", raise_server_exceptions=False)
    body = {"user_id": str(instance.users["target"].id), "role": "exporter", "scope": "all_studies"}
    grants_before = instance.grant_ids()
    return (
        lambda: client.post("/api/access/grants", json=body),
        lambda: instance.grant_ids() == grants_before,
    )


def _revoke_grant(instance: Instance):
    grant_id = instance.grant("target", "exporter", scope="all_studies")
    client = instance.as_user("admin", raise_server_exceptions=False)
    return (
        lambda: client.delete(f"/api/access/grants/{grant_id}"),
        lambda: grant_id in instance.grant_ids(),
    )


def _set_password(instance: Instance):
    client = instance.as_user("admin", raise_server_exceptions=False)
    return (
        lambda: client.put(
            f"/api/user/{instance.users['target'].id}/password",
            data={"new_password": NEW_PASSWORD, "new_password_repeated": NEW_PASSWORD},
        ),
        lambda: instance.password_is_valid("target", OLD_PASSWORD),
    )


def _update_profile(instance: Instance):
    client = instance.as_user("admin", raise_server_exceptions=False)
    return (
        lambda: client.patch(
            f"/api/user/{instance.users['target'].id}", json={"email": "neu@example.org"}
        ),
        lambda: instance.stored_user("target").email is None,
    )


def _deactivate(instance: Instance):
    return (
        lambda: instance.put_deactivated("admin", "target", True, raise_server_exceptions=False),
        lambda: instance.stored_user("target").deactivated is False,
    )


def _revoke_token(instance: Instance):
    token_id = instance.add_api_token("target")
    client = instance.as_user("admin", raise_server_exceptions=False)
    return (
        lambda: client.delete(f"/api/user/{instance.users['target'].id}/api-token/{token_id}"),
        lambda: token_id in instance.api_token_ids("target"),
    )


def _patch_study(field: str):
    def action(instance: Instance):
        study_id = instance.add_study()
        client = instance.as_user("admin", raise_server_exceptions=False)
        return (
            lambda: client.patch(f"/api/study/{study_id}", json={field: True}),
            lambda: getattr(instance.stored_study(), field) is False,
        )

    action.__name__ = f"_patch_study_{field}"
    return action


def _create_study(instance: Instance):
    client = instance.as_user("admin", raise_server_exceptions=False)
    return (
        lambda: client.post("/api/study", json={"display_name": "Neue Studie"}),
        lambda: "Neue Studie" not in instance.study_display_names(),
    )


def _clone_study(instance: Instance):
    study_id = instance.add_study()
    client = instance.as_user("admin", raise_server_exceptions=False)
    return (
        lambda: client.post(f"/api/study/{study_id}/clone", json={"display_name": "Klon"}),
        lambda: "Klon" not in instance.study_display_names(),
    )


def _create_export(instance: Instance):
    study_id = instance.add_study()
    client = instance.as_user("admin", raise_server_exceptions=False)
    return (
        lambda: client.post(f"/api/study/{study_id}/export"),
        lambda: instance.export_job_ids() == set(),
    )


def _create_own_token(instance: Instance):
    client = instance.as_user("target", raise_server_exceptions=False)
    return (
        lambda: client.post("/api/user/me/api-token", json={"name": "Skript"}),
        lambda: instance.api_token_ids("target") == set(),
    )


def _revoke_own_token(instance: Instance):
    token_id = instance.add_api_token("target")
    client = instance.as_user("target", raise_server_exceptions=False)
    return (
        lambda: client.delete(f"/api/user/me/api-token/{token_id}"),
        lambda: token_id in instance.api_token_ids("target"),
    )


@contextlib.contextmanager
def _audit_write_fails():
    """Every flush that would store an audit event raises, as a full disk or a lost
    connection would."""

    def refuse_audit_events(session, flush_context, instances):
        if any(isinstance(row, AccessAuditEvent) for row in session.new):
            raise RuntimeError("audit write failed")

    sqlalchemy_event.listen(Session, "before_flush", refuse_audit_events)
    try:
        yield
    finally:
        sqlalchemy_event.remove(Session, "before_flush", refuse_audit_events)


@contextlib.contextmanager
def _change_write_fails(monkeypatch):
    """The commit of the change raises after its audit event was staged in the session."""

    async def failing_commit(self):
        await self.flush()
        raise RuntimeError("change write failed")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", failing_commit)
        yield


@pytest.mark.parametrize(
    "action",
    [
        _create_grant,
        _revoke_grant,
        _create_user,
        _set_password,
        _update_profile,
        _deactivate,
        _revoke_token,
        _patch_study("deactivated"),
        _patch_study("no_permissions"),
        _create_study,
        _clone_study,
        _create_export,
        _create_own_token,
        _revoke_own_token,
    ],
    ids=lambda action: action.__name__.lstrip("_"),
)
@pytest.mark.parametrize("failing_write", ["audit_event", "change"])
def test_change_and_its_audit_event_are_stored_together(
    isolated_db, monkeypatch, action, failing_write
):
    from medlogserver.api.routes import routes_user

    monkeypatch.setattr(routes_user.config, "API_TOKEN_MANAGEMENT_ENABLED", True)
    instance = _seeded_instance(monkeypatch)
    send, is_unchanged = action(instance)
    failure = (
        _audit_write_fails() if failing_write == "audit_event" else _change_write_fails(monkeypatch)
    )
    with failure:
        response = send()
    unchanged = is_unchanged()
    assert response.status_code == 500, response.text
    assert unchanged, "the change was stored although its audit event was not"
    assert instance.audit_events() == []
    response = send()
    assert response.status_code in (200, 201, 204), response.text
    assert not is_unchanged()
    assert len(instance.audit_events()) == 1


# ── profile changes by user management ───────────────────────────────────────


def test_profile_change_by_user_management_records_old_and_new_values_of_changed_fields(
    sqlite_database, monkeypatch
):
    instance = Instance(monkeypatch)
    instance.add_user("user-manager")
    instance.grant("user-manager", "user_manager")
    instance.add_user("target")
    client = instance.as_user("user-manager")
    target_id = instance.users["target"].id
    response = client.patch(f"/api/user/{target_id}", json={"display_name": "Clara"})
    assert response.status_code == 200, response.text

    # display_name is sent again unchanged and must not show up as a change.
    response = client.patch(
        f"/api/user/{target_id}",
        json={"email": "clara@example.org", "is_email_verified": True, "display_name": "Clara"},
    )

    assert response.status_code == 200, response.text
    events = instance.audit_events()
    assert len(events) == 2, "one event per request that changed something"
    [event] = [event for event in events if "email" in event.details["changes"]]
    assert event.action == "user_updated"
    assert event.actor_user_id == instance.users["user-manager"].id
    assert event.target_user_id == target_id
    assert event.details == {
        "user_name": "target",
        "changes": {
            "email": {"old": None, "new": "clara@example.org"},
            "is_email_verified": {"old": False, "new": True},
        },
    }


def test_profile_update_without_a_real_change_writes_no_audit_event(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("admin")
    instance.grant("admin", "admin")
    instance.add_user("target")
    client = instance.as_user("admin")
    target_id = instance.users["target"].id

    for body in ({}, {"is_email_verified": False}):
        response = client.patch(f"/api/user/{target_id}", json=body)
        assert response.status_code == 200, response.text

    assert instance.audit_events() == []


def test_admin_can_set_the_password_of_a_deactivated_account(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("admin")
    instance.grant("admin", "admin")
    instance.add_user("target", deactivated=True)
    instance.add_password("target", OLD_PASSWORD)

    response = instance.as_user("admin").put(
        f"/api/user/{instance.users['target'].id}/password",
        data={"new_password": NEW_PASSWORD, "new_password_repeated": NEW_PASSWORD},
    )

    assert response.status_code == 200, response.text
    assert instance.password_is_valid("target", NEW_PASSWORD)
    assert instance.stored_user("target").deactivated is True
    assert [event.action for event in instance.audit_events()] == ["password_set"]


# ── identity provider mode ────────────────────────────────────────────────────


def test_identity_provider_mode_does_not_block_deactivation(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch, AccessManagementMode.IDP)
    instance.add_user("admin")
    instance.grant("admin", "admin")
    instance.add_user("user-manager")
    instance.grant("user-manager", "user_manager")
    instance.add_user("target")

    for deactivated in (True, False):
        response = instance.put_deactivated("user-manager", "target", deactivated)
        assert response.status_code == 200, response.text
        assert instance.stored_user("target").deactivated is deactivated
    assert [event.action for event in instance.audit_events()] == [
        "user_deactivated",
        "user_reactivated",
    ]


def test_identity_provider_mode_does_not_block_the_open_access_toggle(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch, AccessManagementMode.IDP)
    instance.add_study()
    instance.add_user("study-admin")
    instance.grant("study-admin", "study_admin", scope="study")
    client = instance.as_user("study-admin")

    for no_permissions in (True, False):
        response = client.patch(
            f"/api/study/{instance.study_id}", json={"no_permissions": no_permissions}
        )
        assert response.status_code == 200, response.text
        assert instance.stored_study().no_permissions is no_permissions
    events = instance.audit_events()
    assert [event.action for event in events] == ["study_open_access_changed"] * 2
    assert [event.details["no_permissions"] for event in events] == [True, False]
