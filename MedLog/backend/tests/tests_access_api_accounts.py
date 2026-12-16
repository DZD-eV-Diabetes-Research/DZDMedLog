"""Creating, listing, deactivating and reactivating accounts, and the audit events this writes.

Live server. Accounts a test changes are created by that test; the module world only holds the
actors. Rules that need a controlled set of administrators, a failing write or another access
management mode are tested in-process (`tests_access_account_rules.py`).
"""

import datetime
import json
import uuid
from dataclasses import dataclass

import pytest
import requests
from medlogserver.access.capabilities import Capability
from medlogserver.access.errors import role_labels_providing

from access_test_helpers import (
    PASSWORD,
    Actor,
    admin_actor,
    assert_refused,
    assert_status,
    call,
    create_actor,
    grant_role_directly,
    list_audit_events,
    login_status,
    set_user_columns_directly,
    unique_name,
    utc_now,
)
from utils import create_test_study, get_medlogserver_base_url


@dataclass
class World:
    study_a: uuid.UUID
    study_b: uuid.UUID
    actors: dict[str, Actor]


@pytest.fixture(scope="module")
def world():
    study_a = create_test_study(study_name=unique_name("Accounts A")).study.id
    study_b = create_test_study(study_name=unique_name("Accounts B")).study.id
    actors = {"admin": admin_actor(), "user_manager": create_actor("user_manager")}
    grant_role_directly(actors["user_manager"], "user_manager", scope="instance")
    yield World(study_a, study_b, actors)


def _events_about(target_user_id: uuid.UUID, action: str) -> list[dict]:
    return list_audit_events(target_user_id=target_user_id, action=action)


def _assert_account_event(event: dict, actor: Actor, target_user_id: uuid.UUID) -> None:
    assert event["actor_user_id"] == actor.user_id, event
    assert event["target_user_id"] == target_user_id, event
    assert event["actor_kind"] == "user", event
    assert event["study_id"] is None, event


def _set_deactivated(actor: Actor, target_user_id: uuid.UUID, deactivated: bool):
    return call(
        actor, "put", f"api/user/{target_user_id}/deactivated", body={"deactivated": deactivated}
    )


def _token_status(token: str) -> int:
    return requests.get(
        f"{get_medlogserver_base_url()}/api/user/me",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    ).status_code


@pytest.mark.parametrize("second_caller", ["user_manager", "admin"])
def test_creating_an_existing_user_name_answers_409(world, second_caller):
    user_name = unique_name("duplicate")
    user_manager = world.actors["user_manager"]
    assert_status(call(user_manager, "post", "api/user", body={"user_name": user_name}), 200)
    response = call(world.actors[second_caller], "post", "api/user", body={"user_name": user_name})
    body = assert_status(response, 409)
    assert user_name in body["detail"]
    assert "WWW-Authenticate" not in response.headers
    created = [
        event
        for event in list_audit_events(action="user_created")
        if event["details"]["user_name"] == user_name
    ]
    assert len(created) == 1, created


def test_user_create_takes_the_password_from_the_body(world):
    user_manager = world.actors["user_manager"]
    with_password = unique_name("with-password")
    response = call(
        user_manager, "post", "api/user", body={"user_name": with_password, "password": PASSWORD}
    )
    created = assert_status(response, 200)
    assert PASSWORD not in response.text
    assert not {"password", "basic_password", "password_hash"} & set(created)
    assert login_status(with_password, PASSWORD) == 200

    without_password = unique_name("without-password")
    assert_status(call(user_manager, "post", "api/user", body={"user_name": without_password}), 200)
    assert login_status(without_password, PASSWORD) == 401

    in_query = unique_name("password-in-query")
    response = call(
        user_manager,
        "post",
        "api/user",
        body={"user_name": in_query},
        query={"user_password": PASSWORD},
    )
    body = assert_status(response, 422)
    assert body["detail"][0]["loc"] == ["query", "user_password"]
    assert "password" in body["detail"][0]["msg"]
    assert login_status(in_query, PASSWORD) == 401
    directory = assert_status(
        call(world.actors["admin"], "get", "api/user/directory", query={"q": in_query}), 200
    )
    assert directory["items"] == [], "a refused creation must not leave an account behind"


def test_user_manager_pre_registers_an_account_for_an_identity_provider_login(world):
    user_manager = world.actors["user_manager"]
    user_name = unique_name("pre-registered")
    response = call(
        user_manager,
        "post",
        "api/user",
        body={"user_name": user_name, "expected_auth_source": "oidc", "password": PASSWORD},
    )
    assert_status(response, 422)
    assert "Passwort" in response.text

    created = assert_status(
        call(
            user_manager,
            "post",
            "api/user",
            body={"user_name": user_name, "expected_auth_source": "oidc"},
        ),
        200,
    )
    assert created["expected_auth_source"] == "oidc"
    assert login_status(user_name, PASSWORD) == 401
    [event] = _events_about(uuid.UUID(created["id"]), "user_created")
    assert event["details"]["expected_auth_source"] == "oidc"
    assert event["details"]["with_password"] is False
    # A study admin finds the account to give it rights before its first login.
    directory = assert_status(
        call(world.actors["admin"], "get", "api/user/directory", query={"q": user_name}), 200
    )
    assert [entry["user_name"] for entry in directory["items"]] == [user_name]


@pytest.mark.parametrize("caller", ["admin", "user_manager"])
def test_user_list_honours_pagination(world, caller):
    actor = world.actors[caller]

    def page(**query):
        response = call(actor, "get", "api/user", query={"order_by": "user_name", **query})
        return assert_status(response, 200)

    first = page(limit=2, offset=0)
    second = page(limit=2, offset=2)
    everything = page(limit=first["total_count"] + 10)
    for listed, offset in ((first, 0), (second, 2), (everything, 0)):
        assert listed["count"] == len(listed["items"]), listed
        assert listed["offset"] == offset
        assert listed["total_count"] == first["total_count"]
    assert len(first["items"]) <= 2 and len(second["items"]) <= 2
    names = [user["user_name"] for user in everything["items"]]
    assert [user["user_name"] for user in first["items"]] == names[0:2]
    assert [user["user_name"] for user in second["items"]] == names[2:4]

    deactivated = create_actor("listed-when-deactivated")
    assert_status(_set_deactivated(world.actors["admin"], deactivated.user_id, True), 200)
    active_only = page(limit=first["total_count"] + 10)
    with_deactivated = page(limit=first["total_count"] + 10, incl_deactivated=True)
    assert deactivated.user_name not in [user["user_name"] for user in active_only["items"]]
    assert deactivated.user_name in [user["user_name"] for user in with_deactivated["items"]]


# Accounts without a grant beyond single studies, which the user manager may (de)activate.
def _plain(world: World, target: Actor) -> None:
    pass


def _interviewer_by_old_flag(world: World, target: Actor) -> None:
    grant_role_directly(target, "interviewer", study_id=world.study_a)


def _exporter_by_stored_grant(world: World, target: Actor) -> None:
    grant_role_directly(target, "exporter", study_id=world.study_a)


def _with_oidc_history(world: World, target: Actor) -> None:
    set_user_columns_directly(target, last_oidc_login_at=datetime.datetime(2026, 1, 1))


@pytest.mark.parametrize(
    "prepare", [_plain, _interviewer_by_old_flag, _exporter_by_stored_grant, _with_oidc_history]
)
def test_user_manager_deactivates_and_reactivates_accounts_without_global_grants(world, prepare):
    target = create_actor("target")
    prepare(world, target)
    user_manager = world.actors["user_manager"]

    body = assert_status(_set_deactivated(user_manager, target.user_id, True), 200)
    assert body["deactivated"] is True
    assert login_status(target.user_name, PASSWORD) == 401
    assert _token_status(target.token) == 401
    assert_status(_set_deactivated(user_manager, target.user_id, True), 200)

    body = assert_status(_set_deactivated(user_manager, target.user_id, False), 200)
    assert body["deactivated"] is False
    assert login_status(target.user_name, PASSWORD) == 200
    assert_status(_set_deactivated(user_manager, target.user_id, False), 200)

    for action in ("user_deactivated", "user_reactivated"):
        events = _events_about(target.user_id, action)
        assert len(events) == 1, f"{action}: setting the same value again writes no event"
        _assert_account_event(events[0], user_manager, target.user_id)


def _second_admin(world: World, target: Actor) -> None:
    grant_role_directly(target, "admin", scope="instance")


def _second_user_manager(world: World, target: Actor) -> None:
    grant_role_directly(target, "user_manager", scope="instance")


def _coordinator(world: World, target: Actor) -> None:
    grant_role_directly(target, "study_coordinator", scope="instance")


def _exporter_of_all_studies(world: World, target: Actor) -> None:
    grant_role_directly(target, "exporter", scope="all_studies")


@pytest.mark.parametrize(
    "prepare", [_second_admin, _second_user_manager, _coordinator, _exporter_of_all_studies]
)
def test_only_admin_deactivates_or_reactivates_privileged_accounts(world, prepare):
    target = create_actor("privileged")
    prepare(world, target)
    user_manager, admin = world.actors["user_manager"], world.actors["admin"]

    refusal = assert_refused(
        _set_deactivated(user_manager, target.user_id, True), "privileged_target"
    )
    assert refusal["roles_providing_it"] == role_labels_providing(Capability.ACCESS_GRANT_GLOBAL)
    assert login_status(target.user_name, PASSWORD) == 200
    assert_status(_set_deactivated(admin, target.user_id, True), 200)

    assert_refused(_set_deactivated(user_manager, target.user_id, False), "privileged_target")
    assert login_status(target.user_name, PASSWORD) == 401
    assert_status(_set_deactivated(admin, target.user_id, False), 200)
    assert login_status(target.user_name, PASSWORD) == 200

    assert len(_events_about(target.user_id, "user_deactivated")) == 1
    assert len(_events_about(target.user_id, "user_reactivated")) == 1


def test_user_manager_is_refused_on_their_own_account_as_privileged_target(world):
    user_manager = create_actor("own-account")
    grant_role_directly(user_manager, "user_manager", scope="instance")
    assert_refused(_set_deactivated(user_manager, user_manager.user_id, True), "privileged_target")
    assert login_status(user_manager.user_name, PASSWORD) == 200


def test_reactivated_account_regains_its_grants_and_the_audit_lists_them(world):
    target = create_actor("regains")
    live_grant = grant_role_directly(target, "interviewer", study_id=world.study_a)
    expired_grant = grant_role_directly(
        target,
        "viewer",
        study_id=world.study_b,
        expires_at=utc_now() - datetime.timedelta(days=1),
    )
    user_manager, admin = world.actors["user_manager"], world.actors["admin"]
    assert_status(_set_deactivated(user_manager, target.user_id, True), 200)

    listed = assert_status(
        call(
            admin,
            "get",
            "api/access/grants",
            query={"user_id": str(target.user_id), "include_expired": True},
        ),
        200,
    )["items"]
    assert {grant["id"] for grant in listed} == {str(live_grant), str(expired_grant)}
    assert all(grant["user"]["deactivated"] is True for grant in listed)
    assert _token_status(target.token) == 401

    assert_status(_set_deactivated(user_manager, target.user_id, False), 200)
    [event] = _events_about(target.user_id, "user_reactivated")
    assert event["details"]["grants_live_again"] == [
        {
            "grant_id": str(live_grant),
            "role": "interviewer",
            "scope": "study",
            "study_id": str(world.study_a),
            "source": "manual",
        }
    ]
    access = assert_status(call(target, "get", "api/user/me/access"), 200)
    assert [role["grant_id"] for role in access["studies"][str(world.study_a)]["roles"]] == [
        str(live_grant)
    ]
    assert_status(call(target, "get", f"api/study/{world.study_a}/event"), 200)


def _put_password_form(actor: Actor, target_id: uuid.UUID, password: str) -> requests.Response:
    return requests.put(
        f"{get_medlogserver_base_url()}/api/user/{target_id}/password",
        data={"new_password": password, "new_password_repeated": password},
        headers={"Authorization": f"Bearer {actor.token}"},
        timeout=30,
    )


def _assert_no_password_in(events: list[dict], password: str) -> None:
    assert password not in json.dumps(events, default=str)


def test_account_changes_by_others_write_one_audit_event(world):
    user_manager = world.actors["user_manager"]
    new_password = "set-by-user-manager-1"

    user_name = unique_name("created-with-password")
    created = assert_status(
        call(user_manager, "post", "api/user", body={"user_name": user_name, "password": PASSWORD}),
        200,
    )
    created_id = uuid.UUID(created["id"])
    events = list_audit_events(target_user_id=created_id)
    assert [event["action"] for event in events] == ["user_created"]
    assert events[0]["details"]["user_name"] == user_name
    _assert_account_event(events[0], user_manager, created_id)
    _assert_no_password_in(events, PASSWORD)

    target = create_actor("password-and-token")
    assert_status(_put_password_form(user_manager, target.user_id, new_password), 200)
    [password_event] = _events_about(target.user_id, "password_set")
    _assert_account_event(password_event, user_manager, target.user_id)
    _assert_no_password_in([password_event], new_password)

    tokens = assert_status(call(user_manager, "get", f"api/user/{target.user_id}/api-token"), 200)
    assert len(tokens) == 1, "precondition: the one login of the target is listed as token"
    token_id = tokens[0]["id"]
    response = call(user_manager, "delete", f"api/user/{target.user_id}/api-token/{token_id}")
    assert_status(response, 204)
    [revoke_event] = _events_about(target.user_id, "token_revoked")
    _assert_account_event(revoke_event, user_manager, target.user_id)
    assert revoke_event["details"]["token_id"] == token_id
    assert _token_status(target.token) == 401


def test_own_account_changes_write_no_audit_event(world):
    target = create_actor("own-changes")
    own_password = "changed-by-myself-1"
    response = requests.put(
        f"{get_medlogserver_base_url()}/api/user/me/password",
        data={
            "old_password": PASSWORD,
            "new_password": own_password,
            "new_password_repeated": own_password,
        },
        headers={"Authorization": f"Bearer {target.token}"},
        timeout=30,
    )
    assert_status(response, 200)
    assert_status(call(target, "patch", "api/user/me", body={"display_name": "Mine"}), 200)
    events = list_audit_events(target_user_id=target.user_id)
    assert [event["action"] for event in events] == ["user_created"]
