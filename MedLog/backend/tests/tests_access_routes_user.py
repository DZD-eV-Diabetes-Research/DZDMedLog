"""Who may read and change user accounts, and which routes need no rights at all.

Live server. Accounts a test changes (password, roles, deactivation, tokens) are created by that
test; the module world only holds actors that are read or act.
"""

import datetime
import uuid
from dataclasses import dataclass

import pytest
import requests
from medlogserver.access.capabilities import Capability
from medlogserver.access.errors import role_labels_providing
from medlogserver.config import Config

from access_test_helpers import (
    ANONYMOUS,
    PASSWORD,
    Actor,
    admin_actor,
    assert_not_found,
    assert_refused,
    assert_status,
    call,
    create_actor,
    give_old_study_flags,
    give_old_user_manager_role,
    grant_role_directly,
    login_status,
    set_user_columns_directly,
    unique_name,
)
from utils import create_test_study, get_medlogserver_base_url, req

ADMIN_ROLE_NAME = Config().ADMIN_ROLE_NAME
USERMANAGER_ROLE_NAME = Config().USERMANAGER_ROLE_NAME

# Without a grant beyond single studies; the user manager may change these accounts.
PLAIN = "plain"
INTERVIEWER = "interviewer"
EXPORTER = "exporter"
# With an instance or all-studies grant; only admins change these accounts.
SECOND_ADMIN = "second_admin"
SECOND_USER_MANAGER = "second_user_manager"
COORDINATOR = "coordinator"
EXPORTER_ALL = "exporter_all"
PRIVILEGED_KINDS = [SECOND_ADMIN, SECOND_USER_MANAGER, COORDINATOR, EXPORTER_ALL]


@dataclass
class World:
    study_id: uuid.UUID
    actors: dict[str, Actor]


@pytest.fixture(scope="module")
def world():
    study = create_test_study(study_name=unique_name("Access User"))
    actors = {"admin": admin_actor()}
    for label in (
        "user_manager",
        "user_manager_by_grant",
        "coordinator",
        "study_admin",
        "interviewer",
        "exporter_all",
        "nobody",
    ):
        actors[label] = create_actor(label)
    give_old_user_manager_role(actors["user_manager"])
    grant_role_directly(actors["user_manager_by_grant"], "user_manager", scope="instance")
    grant_role_directly(actors["coordinator"], "study_coordinator", scope="instance")
    grant_role_directly(actors["exporter_all"], "exporter", scope="all_studies")
    give_old_study_flags(actors["study_admin"], study.study.id, is_study_admin=True)
    give_old_study_flags(actors["interviewer"], study.study.id, is_study_interviewer=True)
    yield World(study_id=study.study.id, actors=actors)


def _create_target(world: World, kind: str) -> Actor:
    """A fresh account of the given kind, with a known password and one login token."""
    target = create_actor(f"target-{kind}")
    if kind == INTERVIEWER:
        give_old_study_flags(target, world.study_id, is_study_interviewer=True)
    elif kind == EXPORTER:
        grant_role_directly(target, "exporter", study_id=world.study_id)
    elif kind == SECOND_ADMIN:
        req(f"api/user/{target.user_id}", method="patch", b={"roles": [ADMIN_ROLE_NAME]})
    elif kind == SECOND_USER_MANAGER:
        give_old_user_manager_role(target)
    elif kind == COORDINATOR:
        grant_role_directly(target, "study_coordinator", scope="instance")
    elif kind == EXPORTER_ALL:
        grant_role_directly(target, "exporter", scope="all_studies")
    return target


def _stored_user(target: Actor) -> dict:
    return req(f"api/user/{target.user_id}")


def _login_token_id(target: Actor) -> str:
    tokens = req(f"api/user/{target.user_id}/api-token")
    assert tokens, "precondition: the login of the target is listed as token"
    return tokens[0]["id"]


def _put_password_form(actor: Actor, target_id, password: str) -> requests.Response:
    return requests.put(
        f"{get_medlogserver_base_url()}/api/user/{target_id}/password",
        data={"new_password": password, "new_password_repeated": password},
        headers={"Authorization": f"Bearer {actor.token}"},
        timeout=30,
    )


@pytest.mark.parametrize(
    "actor_label, allowed",
    [
        ("admin", True),
        ("user_manager", True),
        ("user_manager_by_grant", True),
        ("coordinator", False),
        ("study_admin", False),
        ("interviewer", False),
        ("exporter_all", False),
        ("nobody", False),
    ],
)
def test_user_read_routes_need_user_read(world, actor_label, allowed):
    target = world.actors["interviewer"]
    for path in ("api/user", f"api/user/{target.user_id}", f"api/user/{target.user_id}/api-token"):
        response = call(world.actors[actor_label], "get", path)
        if allowed:
            assert_status(response, 200, path)
        else:
            assert_refused(response, "missing_capability", "user.read", context=path)


def test_user_manager_can_read_privileged_accounts_and_their_tokens(world):
    for target_label in ("coordinator", "user_manager_by_grant"):
        target = world.actors[target_label]
        user_manager = world.actors["user_manager"]
        assert_status(call(user_manager, "get", f"api/user/{target.user_id}"), 200)
        assert_status(call(user_manager, "get", f"api/user/{target.user_id}/api-token"), 200)


@pytest.mark.parametrize("actor_label", ["user_manager", "admin"])
def test_user_routes_answer_404_for_an_unknown_user(world, actor_label):
    actor = world.actors[actor_label]
    unknown = uuid.uuid4()
    assert_not_found(call(actor, "get", f"api/user/{unknown}"), "get")
    assert_not_found(call(actor, "get", f"api/user/{unknown}/api-token"), "tokens")
    assert_not_found(call(actor, "patch", f"api/user/{unknown}", body={"display_name": "Xx"}))
    assert_not_found(_put_password_form(actor, unknown, "irrelevant-pw-1"), "password")
    assert_not_found(call(actor, "delete", f"api/user/{unknown}/api-token/{uuid.uuid4()}"))


@pytest.mark.parametrize(
    "actor_label", ["coordinator", "study_admin", "interviewer", "exporter_all", "nobody"]
)
def test_user_edit_routes_need_user_manage(world, actor_label):
    actor = world.actors[actor_label]
    target = _create_target(world, PLAIN)
    token_id = _login_token_id(target)
    new_name = unique_name("access-created")
    responses = {
        "create": call(actor, "post", "api/user", body={"user_name": new_name}),
        "patch": call(actor, "patch", f"api/user/{target.user_id}", body={"display_name": "Xx"}),
        "password": _put_password_form(actor, target.user_id, "other-pw-4711"),
        "revoke": call(actor, "delete", f"api/user/{target.user_id}/api-token/{token_id}"),
    }
    for route, response in responses.items():
        assert_refused(response, "missing_capability", "user.manage", context=route)
    assert new_name not in {
        user["user_name"] for user in req("api/user", q={"limit": 100000})["items"]
    }
    assert _stored_user(target)["display_name"] != "Xx"
    assert login_status(target.user_name, PASSWORD) == 200
    assert_status(call(target, "get", "api/user/me"), 200)


def test_user_manager_can_not_create_an_account_with_roles_or_a_chosen_id(world):
    chosen_id = str(uuid.uuid4())
    new_name = unique_name("access-new-account")
    body = {
        "user_name": new_name,
        "id": chosen_id,
        "roles": [ADMIN_ROLE_NAME, USERMANAGER_ROLE_NAME],
        "deactivated": True,
    }
    created = assert_status(call(world.actors["user_manager"], "post", "api/user", body=body), 200)
    assert created["id"] != chosen_id
    assert_not_found(call(world.actors["admin"], "get", f"api/user/{chosen_id}"))
    stored = req(f"api/user/{created['id']}")
    assert stored["roles"] == []
    assert stored["deactivated"] is False
    _put_password_form(world.actors["admin"], created["id"], PASSWORD)
    token = req(
        "api/auth/basic/login/token", "post", f={"username": new_name, "password": PASSWORD}
    )
    new_account = Actor(label="new", user_id=created["id"], token=token["access_token"])
    assert_refused(call(new_account, "get", "api/user"), "missing_capability", "user.read")
    assert_refused(
        call(new_account, "get", "api/debug/worker/job"), "missing_capability", "system.manage"
    )


def test_user_manager_can_not_change_roles_through_user_patch(world):
    user_manager = create_actor("user-manager-self")
    give_old_user_manager_role(user_manager)
    refusal = assert_refused(
        call(
            user_manager,
            "patch",
            f"api/user/{user_manager.user_id}",
            body={"roles": [ADMIN_ROLE_NAME]},
        ),
        "privileged_target",
    )
    assert refusal["roles_providing_it"] == role_labels_providing(Capability.ACCESS_GRANT_GLOBAL)
    target = _create_target(world, PLAIN)
    assert_refused(
        call(
            user_manager, "patch", f"api/user/{target.user_id}", body={"roles": [ADMIN_ROLE_NAME]}
        ),
        "missing_capability",
        "access.grant_global",
    )
    assert _stored_user(target)["roles"] == []
    assert req(f"api/user/{user_manager.user_id}")["roles"] == [USERMANAGER_ROLE_NAME]
    assert_refused(
        call(target, "get", "api/debug/worker/job"), "missing_capability", "system.manage"
    )


@pytest.mark.parametrize("actor_label", ["user_manager", "admin"])
def test_user_patch_does_not_change_the_account_id(world, actor_label):
    target = _create_target(world, PLAIN)
    new_id = str(uuid.uuid4())
    response = call(
        world.actors[actor_label], "patch", f"api/user/{target.user_id}", body={"id": new_id}
    )
    assert assert_status(response, 200)["id"] == str(target.user_id)
    assert_status(call(world.actors["admin"], "get", f"api/user/{target.user_id}"), 200)
    assert_not_found(call(world.actors["admin"], "get", f"api/user/{new_id}"))


def test_admin_can_still_assign_legacy_roles_until_the_grants_api_exists(world):
    target = _create_target(world, PLAIN)
    response = call(
        world.actors["admin"],
        "patch",
        f"api/user/{target.user_id}",
        body={"roles": [USERMANAGER_ROLE_NAME]},
    )
    assert_status(response, 200)
    assert_status(call(target, "get", "api/user"), 200)


@pytest.mark.parametrize("kind", PRIVILEGED_KINDS + ["user_manager_itself"])
def test_user_manager_can_not_edit_privileged_accounts(world, kind):
    user_manager, target = _user_manager_and_privileged_target(world, kind, "editor")
    for body in ({"display_name": "Changed Name"}, {"deactivated": True}):
        response = call(user_manager, "patch", f"api/user/{target.user_id}", body=body)
        assert_refused(response, "privileged_target", context=f"{kind} {body}")
    stored = _stored_user(target)
    assert stored["display_name"] != "Changed Name"
    assert stored["deactivated"] is False
    if kind != "user_manager_itself":
        response = call(
            world.actors["admin"],
            "patch",
            f"api/user/{target.user_id}",
            body={"display_name": "By Admin"},
        )
        assert assert_status(response, 200)["display_name"] == "By Admin"


def _user_manager_and_privileged_target(world: World, kind: str, purpose: str):
    """Only the own account as target needs a fresh user manager: if the refusal broke, the
    shared one would be changed for every later test."""
    if kind != "user_manager_itself":
        return world.actors["user_manager"], _create_target(world, kind)
    user_manager = create_actor(f"user-manager-{purpose}")
    give_old_user_manager_role(user_manager)
    return user_manager, user_manager


@pytest.mark.parametrize("kind", [SECOND_ADMIN, EXPORTER_ALL])
def test_user_manager_can_not_reactivate_or_edit_deactivated_privileged_accounts(world, kind):
    target = _create_target(world, kind)
    deactivate = call(
        world.actors["admin"], "patch", f"api/user/{target.user_id}", body={"deactivated": True}
    )
    assert_status(deactivate, 200)
    user_manager = world.actors["user_manager"]
    for body in ({"deactivated": False}, {"display_name": "Changed Name"}):
        response = call(user_manager, "patch", f"api/user/{target.user_id}", body=body)
        assert_refused(response, "privileged_target", context=f"{kind} {body}")
    stored = _stored_user(target)
    assert stored["deactivated"] is True
    assert stored["display_name"] != "Changed Name"


@pytest.mark.parametrize("kind", [PLAIN, INTERVIEWER, EXPORTER])
def test_user_manager_edits_accounts_without_global_grants(world, kind):
    target = _create_target(world, kind)
    user_manager = world.actors["user_manager"]
    response = call(
        user_manager, "patch", f"api/user/{target.user_id}", body={"display_name": "By UM"}
    )
    assert assert_status(response, 200)["display_name"] == "By UM"
    assert_status(
        call(user_manager, "patch", f"api/user/{target.user_id}", body={"deactivated": True}), 200
    )
    assert login_status(target.user_name, PASSWORD) == 401
    assert_status(
        call(user_manager, "patch", f"api/user/{target.user_id}", body={"deactivated": False}), 200
    )


def test_nobody_deactivates_their_own_account(world):
    second_admin = _create_target(world, SECOND_ADMIN)
    response = call(
        second_admin, "patch", f"api/user/{second_admin.user_id}", body={"deactivated": True}
    )
    assert_refused(response, "self_action")
    assert login_status(second_admin.user_name, PASSWORD) == 200
    response = call(
        second_admin, "patch", f"api/user/{second_admin.user_id}", body={"display_name": "Own Name"}
    )
    assert_status(response, 200)


@pytest.mark.parametrize("kind", PRIVILEGED_KINDS + ["user_manager_itself"])
def test_user_manager_can_not_set_the_password_of_privileged_accounts(world, kind):
    user_manager, target = _user_manager_and_privileged_target(world, kind, "password")
    assert_refused(
        _put_password_form(user_manager, target.user_id, "taken-over-pw-1"), "privileged_target"
    )
    assert login_status(target.user_name, "taken-over-pw-1") == 401
    assert login_status(target.user_name, PASSWORD) == 200


def test_admin_sets_the_password_of_another_admin(world):
    target = _create_target(world, SECOND_ADMIN)
    assert_status(_put_password_form(world.actors["admin"], target.user_id, "new-admin-pw-1"), 200)
    assert login_status(target.user_name, "new-admin-pw-1") == 200


@pytest.mark.parametrize(
    "oidc_state",
    [
        {"last_oidc_login_at": datetime.datetime(2026, 1, 1)},
        {"expected_auth_source": "oidc"},
    ],
    ids=["oidc_login_history", "expected_oidc_login"],
)
def test_user_manager_can_not_set_a_password_on_oidc_accounts(world, oidc_state):
    target = _create_target(world, PLAIN)
    set_user_columns_directly(target, **oidc_state)
    response = _put_password_form(world.actors["user_manager"], target.user_id, "second-way-in-1")
    refusal = assert_refused(response, "privileged_target")
    assert "OpenID Connect" in refusal["detail"]
    assert login_status(target.user_name, "second-way-in-1") == 401
    assert_status(_put_password_form(world.actors["admin"], target.user_id, "set-by-admin-1"), 200)
    assert login_status(target.user_name, "set-by-admin-1") == 200


@pytest.mark.parametrize("kind", [PLAIN, INTERVIEWER, EXPORTER])
def test_user_manager_can_set_the_password_of_local_accounts_without_global_grants(world, kind):
    target = _create_target(world, kind)
    assert_status(
        _put_password_form(world.actors["user_manager"], target.user_id, "reset-pw-77"), 200
    )
    assert login_status(target.user_name, "reset-pw-77") == 200


def test_user_manager_can_not_revoke_tokens_of_privileged_accounts(world):
    user_manager = world.actors["user_manager"]
    privileged = _create_target(world, SECOND_USER_MANAGER)
    path = f"api/user/{privileged.user_id}/api-token/{_login_token_id(privileged)}"
    assert_refused(call(user_manager, "delete", path), "privileged_target")
    assert_status(call(privileged, "get", "api/user/me"), 200)
    assert_status(call(world.actors["admin"], "delete", path), 204)
    assert call(privileged, "get", "api/user/me").status_code == 401

    plain = _create_target(world, PLAIN)
    path = f"api/user/{plain.user_id}/api-token/{_login_token_id(plain)}"
    assert_status(call(user_manager, "delete", path), 204)
    assert call(plain, "get", "api/user/me").status_code == 401


def test_login_only_routes_admit_users_without_grants(world):
    paths = ["api/user/me", "api/config/event-types", "api/health/report", "api/role"]
    for path in paths:
        assert_status(call(world.actors["nobody"], "get", path), 200, path)
        assert call(ANONYMOUS, "get", path).status_code == 401, path
    assert_status(call(world.actors["nobody"], "patch", "api/user/me", body={}), 200)
    assert call(ANONYMOUS, "patch", "api/user/me", body={}).status_code == 401


def test_own_profile_update_does_not_change_roles_deactivation_or_id(world):
    account = create_actor("own-profile")
    body = {
        "display_name": "Own Profile",
        "roles": [ADMIN_ROLE_NAME],
        "deactivated": True,
        "id": str(uuid.uuid4()),
    }
    updated = assert_status(call(account, "patch", "api/user/me", body=body), 200)
    assert updated["display_name"] == "Own Profile"
    assert updated["id"] == str(account.user_id)
    stored = req(f"api/user/{account.user_id}")
    assert stored["roles"] == []
    assert stored["deactivated"] is False
    assert_refused(call(account, "get", "api/user"), "missing_capability", "user.read")


def test_wrong_old_password_is_refused_and_the_login_stays_valid(world):
    account = create_actor("own-password")

    def change(old_password: str, new_password: str):
        return requests.put(
            f"{get_medlogserver_base_url()}/api/user/me/password",
            data={
                "old_password": old_password,
                "new_password": new_password,
                "new_password_repeated": new_password,
            },
            headers={"Authorization": f"Bearer {account.token}"},
            timeout=30,
        )

    assert change("not-my-password", "whatever-pw-1").status_code == 400
    assert_status(call(account, "get", "api/user/me"), 200)
    assert assert_status(change(PASSWORD, "my-new-pw-1"), 200) is True
    assert login_status(account.user_name, "my-new-pw-1") == 200


@pytest.mark.parametrize("caller", ["anonymous", "invalid_token"])
def test_public_routes_answer_without_login(caller):
    actor = (
        ANONYMOUS
        if caller == "anonymous"
        else Actor(label="stale", user_id=None, token="no.such-token")
    )
    paths = [
        "api/health",
        "api/config/version",
        "api/config/branding",
        "api/config/drugdata",
        "api/config/api-token",
        "api/config/announcements",
        "api/auth/list",
    ]
    for path in paths:
        assert_status(call(actor, "get", path), 200, f"{caller} {path}")
    assert call(actor, "post", "api/auth/logout").status_code not in (401, 403, 500)


def test_self_registration_stays_switched_off():
    user_name = f"accessregister{uuid.uuid4().hex[:8]}"
    response = call(
        ANONYMOUS,
        "post",
        "api/auth/basic/register",
        query={
            "password": "pw-12345678",
            "password_repeat": "pw-12345678",
            "user_name": user_name,
            "email": f"{user_name}@test.de",
        },
    )
    assert response.status_code == 403, response.text
    assert user_name not in {
        user["user_name"] for user in req("api/user", q={"limit": 100000})["items"]
    }


@pytest.mark.parametrize("actor_label", ["nobody", "user_manager", "coordinator"])
def test_login_only_drug_and_schema_routes_answer_every_logged_in_user(world, actor_label):
    actor = world.actors[actor_label]
    drug = req("api/drug/search", q={"search_term": "Test2Drug"})["items"]
    assert drug, "precondition: the dummy drug index answers"
    drug_id = drug[0]["drug"]["id"]
    field_definitions = req("api/drug/field_def")
    reference_fields = [
        field for field in field_definitions["attrs_ref"] if field.get("field_name")
    ]
    code_systems = req("api/drug/code_def")
    paths = [
        "api/drug/search?search_term=Test2Drug",
        f"api/drug/id/{drug_id}",
        "api/drug/field_def",
        "api/drug/code_def",
        "api/drug/db/update",
    ]
    if reference_fields:
        field_name = reference_fields[0]["field_name"]
        paths += [f"api/drug/field_def/{field_name}", f"api/drug/field_def/{field_name}/refs"]
    if code_systems:
        paths.append(f"api/drug/code_def/{code_systems[0]['id']}")
    for path in paths:
        response = call(actor, "get", path)
        assert response.status_code not in (401, 403, 404), f"{path}: {response.text[:300]}"
        assert call(ANONYMOUS, "get", path).status_code == 401, path
    schema = call(actor, "get", "api/export/schema/json")
    assert schema.status_code in (200, 503), schema.text[:300]
    assert call(ANONYMOUS, "get", "api/export/schema/json").status_code == 401


@pytest.mark.parametrize(
    "actor_label", ["user_manager", "coordinator", "study_admin", "exporter_all", "nobody"]
)
def test_debug_worker_job_listing_needs_system_manage(world, actor_label):
    assert_refused(
        call(world.actors[actor_label], "get", "api/debug/worker/job"),
        "missing_capability",
        "system.manage",
    )


def test_admin_lists_worker_jobs(world):
    assert isinstance(
        assert_status(call(world.actors["admin"], "get", "api/debug/worker/job"), 200), list
    )
