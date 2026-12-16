"""Audit events of actions done with an API token name that token, managed token or login
token; actions done in a browser session name none.

In-process on a throwaway database, with the real login check: requests carry the plain token
as `Authorization: Bearer`. See `access_instance.py`.
"""

import pytest

from access_instance import Instance
from isolated_db import isolated_database, isolated_db  # noqa: F401

pytestmark = pytest.mark.no_live_server


@pytest.fixture
def sqlite_database(request, tmp_path, monkeypatch):
    """One SQLite variant: the audit events do not depend on the database."""
    with isolated_database("sqlite_fk_on", request, tmp_path, monkeypatch) as sqlite_database:
        yield sqlite_database


def _bearer(plain_token: str) -> dict:
    return {"Authorization": f"Bearer {plain_token}"}


def _events_with_action(instance: Instance, action: str) -> list:
    return [event for event in instance.audit_events() if event.action == action]


def test_logout_with_a_managed_api_token_records_its_revocation(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    owner = instance.add_user("owner")
    token_id, plain_token = instance.add_managed_api_token("owner")

    response = instance.client.post("/api/auth/logout", headers=_bearer(plain_token))

    assert response.status_code == 200, response.text
    assert token_id not in instance.api_token_ids("owner")
    (event,) = _events_with_action(instance, "token_revoked")
    assert event.actor_kind == "user"
    assert event.actor_user_id == owner.id
    assert event.actor_token_id == token_id
    assert event.target_user_id == owner.id
    assert event.details == {"user_name": "owner", "token_id": str(token_id), "via": "logout"}


def test_export_started_with_an_export_token_names_the_token_in_the_audit_log(
    sqlite_database, monkeypatch
):
    from medlogserver.access.resolver import TokenPreset, TokenScope

    instance = Instance(monkeypatch)
    owner = instance.add_user("exporter")
    study_id = instance.add_study()
    instance.grant("exporter", "exporter", scope="study")
    token_id, plain_token = instance.add_managed_api_token(
        "exporter", TokenScope(preset=TokenPreset.EXPORT)
    )

    response = instance.client.post(f"/api/study/{study_id}/export", headers=_bearer(plain_token))

    assert response.status_code == 200, response.text
    (event,) = _events_with_action(instance, "export_created")
    assert event.actor_user_id == owner.id
    assert event.actor_token_id == token_id
    assert event.study_id == study_id


def test_account_change_made_with_a_full_token_names_the_token_in_the_audit_log(
    sqlite_database, monkeypatch
):
    instance = Instance(monkeypatch)
    admin = instance.add_user("admin")
    instance.grant("admin", "admin")
    target = instance.add_user("target")
    token_id, plain_token = instance.add_managed_api_token("admin")

    response = instance.client.put(
        f"/api/user/{target.id}/deactivated",
        json={"deactivated": True},
        headers=_bearer(plain_token),
    )

    assert response.status_code == 200, response.text
    (event,) = instance.audit_events()
    assert event.target_user_id == target.id
    assert event.actor_user_id == admin.id
    assert event.actor_token_id == token_id


def _deactivate(client, target, **request_options):
    return client.put(
        f"/api/user/{target.id}/deactivated", json={"deactivated": True}, **request_options
    )


def _add_admin_with_password(instance: Instance):
    admin = instance.add_user("admin")
    instance.grant("admin", "admin")
    instance.add_password("admin", "admin-password")
    return admin


def test_account_change_made_with_a_login_token_names_the_token_in_the_audit_log(
    sqlite_database, monkeypatch
):
    instance = Instance(monkeypatch)
    admin = _add_admin_with_password(instance)
    target = instance.add_user("target")
    login = instance.client.post(
        "/api/auth/basic/login/token",
        data={"username": "admin", "password": "admin-password"},
    )
    assert login.status_code == 200, login.text
    (login_token_id,) = instance.api_token_ids("admin")

    response = _deactivate(
        instance.client, target, headers=_bearer(login.json()["access_token"])
    )

    assert response.status_code == 200, response.text
    (event,) = instance.audit_events()
    assert event.actor_user_id == admin.id
    assert event.actor_token_id == login_token_id


def test_account_change_made_in_a_browser_session_names_no_token_in_the_audit_log(
    sqlite_database, monkeypatch
):
    instance = Instance(monkeypatch)
    admin = _add_admin_with_password(instance)
    target = instance.add_user("target")
    login = instance.client.post(
        "/api/auth/basic/login/session",
        json={"username": "admin", "password": "admin-password"},
        follow_redirects=False,
    )
    assert login.status_code == 303, login.text
    # The session cookie is marked secure, the test client would not send it over http.
    session_cookie = "; ".join(f"{name}={value}" for name, value in login.cookies.items())

    response = _deactivate(instance.client, target, headers={"Cookie": session_cookie})

    assert response.status_code == 200, response.text
    (event,) = instance.audit_events()
    assert event.actor_user_id == admin.id
    assert event.actor_token_id is None
