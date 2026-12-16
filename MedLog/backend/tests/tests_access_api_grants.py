"""Who may grant, revoke and see which roles, the access list of a study and the user directory.

Live server. The module world is only read or acts; every test that changes rights does so on
fresh target accounts. Rules that need a controlled set of administrators or another access
management mode are tested in-process (`tests_access_grant_rules.py`).
"""

import datetime
import uuid
from dataclasses import dataclass

import pytest

from access_test_helpers import (
    ANONYMOUS,
    Actor,
    admin_actor,
    assert_not_found,
    assert_refused,
    assert_status,
    call,
    create_actor,
    grant_role_directly,
    list_audit_events,
    set_user_columns_directly,
    unique_name,
    utc_now,
)
from utils import create_test_study, req

OIDC_SOURCE = "oidc:localtestoidc"


def _grant_events(target_user_id: uuid.UUID) -> list[dict]:
    """Grant events about the account, without the event of its creation."""
    return [
        event
        for event in list_audit_events(target_user_id=target_user_id)
        if event["action"] in ("grant_created", "grant_revoked")
    ]


@dataclass
class World:
    study_a: uuid.UUID
    study_b: uuid.UUID
    study_d: uuid.UUID
    study_a_name: str
    actors: dict[str, Actor]


@pytest.fixture(scope="module")
def world():
    study_a_name = unique_name("Grants A")
    study_a = create_test_study(study_name=study_a_name).study.id
    study_b = create_test_study(study_name=unique_name("Grants B")).study.id
    study_d = create_test_study(study_name=unique_name("Grants D")).study.id
    actors = {"admin": admin_actor()}
    for label in (
        "user_manager",
        "user_manager_legacy",
        "coordinator",
        "study_admin",
        "study_admin_legacy",
        "study_admin_of_d",
        "interviewer",
        "viewer",
        "exporter_all",
        "nobody",
    ):
        actors[label] = create_actor(label)
    grant_role_directly(actors["user_manager"], "user_manager", scope="instance")
    grant_role_directly(
        actors["user_manager_legacy"], "user_manager", scope="instance", source="legacy"
    )
    grant_role_directly(actors["coordinator"], "study_coordinator", scope="instance")
    grant_role_directly(actors["study_admin"], "study_admin", study_id=study_a)
    grant_role_directly(actors["study_admin"], "viewer", study_id=study_b)
    grant_role_directly(
        actors["study_admin_legacy"], "study_admin", study_id=study_a, source="legacy"
    )
    grant_role_directly(actors["study_admin_of_d"], "study_admin", study_id=study_d)
    grant_role_directly(actors["interviewer"], "interviewer", study_id=study_a)
    grant_role_directly(actors["viewer"], "viewer", study_id=study_a)
    grant_role_directly(actors["exporter_all"], "exporter", scope="all_studies")
    req(f"api/study/{study_d}", method="patch", b={"deactivated": True})

    access = assert_status(call(actors["coordinator"], "get", "api/user/me/access"), 200)
    assert access["mode"] != "idp", "the test server must not run in idp mode"
    assert str(study_a) in access["studies"], "direct grants are not visible to the server"
    yield World(study_a, study_b, study_d, study_a_name, actors)


def _grant_body(target: Actor, role: str, study_id=None, scope=None, **extra) -> dict:
    scope = scope or ("study" if study_id else "instance")
    return {
        "user_id": str(target.user_id),
        "role": role,
        "scope": scope,
        "study_id": study_id and str(study_id),
        **extra,
    }


def _post_grant(actor: Actor, body: dict):
    return call(actor, "post", "api/access/grants", body)


def _grants_of(target: Actor, include_expired: bool = False) -> list:
    query = {"user_id": str(target.user_id)}
    if include_expired:
        query["include_expired"] = "true"
    return req("api/access/grants", q=query)["items"]


def _sees_study(actor: Actor, study_id) -> bool:
    return str(study_id) in req("api/user/me/access", access_token=actor.token)["studies"]


# ── granting ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "actor_label, role, scope_key",
    [
        ("admin", "admin", None),
        ("admin", "exporter", "all_studies"),
        ("user_manager", "study_admin", "study_a"),
        ("coordinator", "interviewer", "study_a"),
        ("study_admin", "viewer", "study_a"),
        ("study_admin_legacy", "viewer", "study_a"),
    ],
)
def test_nobody_grants_rights_to_themselves(world, actor_label, role, scope_key):
    actor = world.actors[actor_label]
    if actor.user_id is None:
        actor = Actor(actor.label, uuid.UUID(req("api/user/me")["id"]), actor.token)
    if scope_key == "study_a":
        body = _grant_body(actor, role, study_id=world.study_a)
    else:
        body = _grant_body(actor, role, scope=scope_key or "instance")
    events_before = len(_grant_events(actor.user_id))
    assert_refused(_post_grant(actor, body), "self_action")
    assert len(_grant_events(actor.user_id)) == events_before


@pytest.mark.parametrize(
    "actor_label, role, study_key",
    [
        ("study_admin", "study_admin", "study_a"),
        ("study_admin", "viewer", "study_a"),
        ("study_admin_legacy", "interviewer", "study_a"),
        ("study_admin_of_d", "viewer", "study_d"),
        ("coordinator", "exporter", "study_b"),
        ("user_manager", "interviewer", "study_b"),
        ("user_manager_legacy", "interviewer", "study_b"),
        ("admin", "viewer", "study_b"),
    ],
)
def test_access_managers_grant_study_roles_on_their_studies(world, actor_label, role, study_key):
    actor = world.actors[actor_label]
    study_id = getattr(world, study_key)
    target = create_actor("grant-target")
    body = assert_status(
        _post_grant(actor, _grant_body(target, role, study_id=study_id)), 201, actor_label
    )
    assert body["user_id"] == str(target.user_id)
    assert (body["role"], body["scope"], body["study_id"]) == (role, "study", str(study_id))
    assert body["source"] == "manual"
    granted = req("api/user/me/access", access_token=target.token)["studies"][str(study_id)]
    assert body["id"] in [assignment["grant_id"] for assignment in granted["roles"]]
    assert_status(call(target, "get", f"api/study/{study_id}/event"), 200)


def test_grant_with_expiry_and_reason_is_stored_as_given(world):
    target = create_actor("grant-expiring")
    expires_at = (utc_now() + datetime.timedelta(days=30)).replace(microsecond=0)
    body = assert_status(
        _post_grant(
            world.actors["study_admin"],
            _grant_body(
                target,
                "viewer",
                study_id=world.study_a,
                expires_at=expires_at.isoformat(),
                reason="Projektstart",
            ),
        ),
        201,
    )
    assert body["reason"] == "Projektstart"
    assert body["expires_at"].startswith(expires_at.isoformat())
    assert body["granted_by_user_id"] == str(world.actors["study_admin"].user_id)


@pytest.mark.parametrize(
    "actor_label, study_key, expected",
    [
        ("interviewer", "study_a", "missing_capability"),
        ("viewer", "study_a", "missing_capability"),
        ("exporter_all", "study_a", "missing_capability"),
        ("study_admin", "study_b", "missing_capability"),  # only viewer on B
        ("study_admin_legacy", "study_b", "not_found"),
        ("nobody", "study_a", "not_found"),
    ],
)
def test_granting_a_study_role_needs_access_manage_on_that_study(
    world, actor_label, study_key, expected
):
    actor = world.actors[actor_label]
    study_id = getattr(world, study_key)
    for target_id in (create_actor("refused-target").user_id, uuid.uuid4()):
        body = {
            "user_id": str(target_id),
            "role": "viewer",
            "scope": "study",
            "study_id": str(study_id),
        }
        response = _post_grant(actor, body)
        if expected == "not_found":
            assert_not_found(response, actor_label)
        else:
            assert_refused(response, "missing_capability", "access.manage")


@pytest.mark.parametrize(
    "actor_label", ["study_admin", "coordinator", "user_manager", "user_manager_legacy"]
)
def test_only_admin_grants_all_studies_and_instance_roles(world, actor_label):
    target = create_actor("global-target")
    for body in (
        _grant_body(target, "exporter", scope="all_studies"),
        _grant_body(target, "study_coordinator", scope="instance"),
    ):
        assert_refused(
            _post_grant(world.actors[actor_label], body),
            "missing_capability",
            "access.grant_global",
        )
    assert _grants_of(target) == []


def test_admin_grants_all_studies_and_instance_roles(world):
    target = create_actor("global-target")
    admin = world.actors["admin"]
    assert_status(_post_grant(admin, _grant_body(target, "exporter", scope="all_studies")), 201)
    assert_status(
        _post_grant(admin, _grant_body(target, "study_coordinator", scope="instance")), 201
    )
    access = req("api/user/me/access", access_token=target.token)
    assert access["instance"]["capabilities"] == ["study.create"]
    assert "export.run" in access["all_studies"]["capabilities"]


def test_grant_requests_for_unknown_or_deactivated_users_or_unfitting_roles_are_rejected(world):
    admin = world.actors["admin"]
    target = create_actor("invalid-target")
    deactivated = create_actor("deactivated-target")
    set_user_columns_directly(deactivated, deactivated=True)
    past = (utc_now() - datetime.timedelta(hours=1)).isoformat()
    study_a = str(world.study_a)
    unprocessable = [
        {"user_id": str(uuid.uuid4()), "role": "viewer", "scope": "study", "study_id": study_a},
        _grant_body(deactivated, "viewer", study_id=world.study_a),
        _grant_body(target, "superuser", study_id=world.study_a),
        _grant_body(target, "viewer", scope="instance"),
        _grant_body(target, "admin", study_id=world.study_a),
        _grant_body(target, "study_coordinator", scope="all_studies"),
        {**_grant_body(target, "exporter", scope="all_studies"), "study_id": study_a},
        _grant_body(target, "viewer", scope="study"),
        _grant_body(target, "viewer", scope="global"),
        {**_grant_body(target, "viewer", study_id=world.study_a), "source": "config"},
        _grant_body(target, "viewer", study_id=world.study_a, expires_at=past),
    ]
    for body in unprocessable:
        assert_status(_post_grant(admin, body), 422, str(body))
    assert_not_found(_post_grant(admin, _grant_body(target, "viewer", study_id=uuid.uuid4())))
    assert _grants_of(target) == []
    assert _grant_events(target.user_id) == []


def test_duplicate_grant_is_refused_and_an_expired_one_is_replaced(world):
    admin = world.actors["admin"]
    target = create_actor("duplicate-target")
    body = _grant_body(target, "viewer", study_id=world.study_a)
    assert_status(_post_grant(admin, body), 201)
    refused = assert_status(_post_grant(admin, body), 409)
    assert refused["detail"]
    assert len(_grants_of(target)) == 1

    expired_target = create_actor("expired-target")
    expired_id = grant_role_directly(
        expired_target,
        "viewer",
        study_id=world.study_b,
        expires_at=utc_now() - datetime.timedelta(hours=1),
    )
    created = assert_status(
        _post_grant(admin, _grant_body(expired_target, "viewer", study_id=world.study_b)), 201
    )
    rows = _grants_of(expired_target, include_expired=True)
    assert [row["id"] for row in rows] == [created["id"]]
    (event,) = list_audit_events(target_user_id=expired_target.user_id, action="grant_created")
    assert event["details"]["replaced_expired_grant_id"] == str(expired_id)


def test_same_role_from_another_source_can_be_granted_manually(world):
    target = create_actor("two-sources")
    grant_role_directly(target, "viewer", study_id=world.study_a, source=OIDC_SOURCE)
    assert_status(
        _post_grant(
            world.actors["study_admin"], _grant_body(target, "viewer", study_id=world.study_a)
        ),
        201,
    )
    assert sorted(row["source"] for row in _grants_of(target)) == ["manual", OIDC_SOURCE]


def test_global_grant_makes_the_account_editable_only_by_admin(world):
    user_manager = world.actors["user_manager"]
    target = create_actor("becomes-privileged")
    patch = {"display_name": "Neuer Name"}
    assert_status(call(user_manager, "patch", f"api/user/{target.user_id}", patch), 200)
    created = assert_status(
        _post_grant(world.actors["admin"], _grant_body(target, "exporter", scope="all_studies")),
        201,
    )
    assert_refused(
        call(user_manager, "patch", f"api/user/{target.user_id}", patch), "privileged_target"
    )
    assert_status(call(world.actors["admin"], "delete", f"api/access/grants/{created['id']}"), 204)
    assert_status(call(user_manager, "patch", f"api/user/{target.user_id}", patch), 200)
    # account rules limit editing the account, not study grants to it
    other_user_manager = create_actor("privileged-target")
    grant_role_directly(other_user_manager, "user_manager", scope="instance")
    assert_status(
        _post_grant(
            world.actors["study_admin"],
            _grant_body(other_user_manager, "viewer", study_id=world.study_a),
        ),
        201,
    )


# ── revoking ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "role, study_scoped, holder_has_access_manage",
    [("study_admin", True, True), ("interviewer", True, False), ("exporter", False, False)],
)
def test_users_may_give_up_their_own_grants(world, role, study_scoped, holder_has_access_manage):
    holder = create_actor("gives-up")
    if study_scoped:
        grant_id = grant_role_directly(holder, role, study_id=world.study_a)
    else:
        grant_id = grant_role_directly(holder, role, scope="all_studies")
    assert_status(call(holder, "delete", f"api/access/grants/{grant_id}"), 204)
    assert_not_found(call(holder, "get", f"api/study/{world.study_a}/event"))
    (event,) = list_audit_events(target_user_id=holder.user_id, action="grant_revoked")
    assert str(event["actor_user_id"]) == str(holder.user_id)


@pytest.mark.parametrize(
    "source, expected_reason",
    [
        (OIDC_SOURCE, "managed_by_idp"),
        ("oidc:other-provider", "managed_by_idp"),
        ("config", "managed_by_config"),
        ("legacy", None),
        ("provisioning", None),
        ("manual", None),
    ],
)
@pytest.mark.parametrize("actor_label", ["study_admin", "admin"])
def test_only_grants_managed_in_medlog_can_be_revoked(world, source, expected_reason, actor_label):
    target = create_actor("revoke-by-source")
    grant_id = grant_role_directly(target, "viewer", study_id=world.study_a, source=source)
    response = call(world.actors[actor_label], "delete", f"api/access/grants/{grant_id}")
    if expected_reason:
        assert_refused(response, expected_reason, status=409)
        assert _sees_study(target, world.study_a)
        assert _grant_events(target.user_id) == []
    else:
        assert_status(response, 204)
        assert not _sees_study(target, world.study_a)
        (event,) = list_audit_events(target_user_id=target.user_id, action="grant_revoked")
        assert event["source"] == source


def test_grants_outside_the_callers_reach_are_not_revealed_on_revoke(world):
    target = create_actor("out-of-reach")
    grant_on_b = grant_role_directly(target, "viewer", study_id=world.study_b)
    instance_grant = grant_role_directly(target, "study_coordinator", scope="instance")
    all_studies_grant = grant_role_directly(target, "viewer", scope="all_studies")
    actors = world.actors
    hidden = [
        ("study_admin", grant_on_b),  # only viewer on B: grants on B stay hidden
        ("study_admin_legacy", grant_on_b),
        ("coordinator", instance_grant),
        ("study_admin", uuid.uuid4()),
        ("admin", uuid.uuid4()),
    ]
    for actor_label, grant_id in hidden:
        assert_not_found(call(actors[actor_label], "delete", f"api/access/grants/{grant_id}"))
    # visible, but granted only by admins
    for actor_label, grant_id in [
        ("user_manager", instance_grant),
        ("study_admin", all_studies_grant),
    ]:
        assert_refused(
            call(actors[actor_label], "delete", f"api/access/grants/{grant_id}"),
            "missing_capability",
            "access.grant_global",
        )
    assert len(_grants_of(target)) == 3
    assert_status(call(actors["admin"], "delete", f"api/access/grants/{all_studies_grant}"), 204)


def test_grants_of_deactivated_users_stay_listed_and_revocable(world):
    target = create_actor("deactivated-holder")
    grant_id = grant_role_directly(target, "viewer", study_id=world.study_a)
    set_user_columns_directly(target, deactivated=True)
    study_admin = world.actors["study_admin"]
    rows = assert_status(
        call(
            study_admin,
            "get",
            "api/access/grants",
            query={"study_id": str(world.study_a), "limit": 0},
        ),
        200,
    )["items"]
    (row,) = [row for row in rows if row["id"] == str(grant_id)]
    assert row["user"]["deactivated"] is True
    assert row["revocable_by_me"] is True
    assert_status(call(study_admin, "delete", f"api/access/grants/{grant_id}"), 204)
    assert list_audit_events(target_user_id=target.user_id, action="grant_revoked")


# ── listing ───────────────────────────────────────────────────────────────────


def test_grant_list_shows_each_caller_the_grants_it_may_see(world):
    target = create_actor("listed")
    grants = {
        "on_a": grant_role_directly(target, "viewer", study_id=world.study_a),
        "on_b": grant_role_directly(target, "viewer", study_id=world.study_b),
        "all_studies": grant_role_directly(target, "exporter", scope="all_studies"),
        "instance": grant_role_directly(target, "study_coordinator", scope="instance"),
    }
    expected = {
        "admin": {"on_a", "on_b", "all_studies", "instance"},
        "user_manager": {"on_a", "on_b", "all_studies", "instance"},
        "user_manager_legacy": {"on_a", "on_b", "all_studies", "instance"},
        "study_admin": {"on_a", "all_studies"},
        "coordinator": {"on_a", "on_b", "all_studies"},
        "interviewer": set(),
    }
    names_by_id = {str(grant_id): name for name, grant_id in grants.items()}
    for actor_label, visible in expected.items():
        rows = assert_status(
            call(
                world.actors[actor_label],
                "get",
                "api/access/grants",
                query={"user_id": str(target.user_id)},
            ),
            200,
        )["items"]
        assert {names_by_id[row["id"]] for row in rows} == visible, actor_label
    # The target is a coordinator itself, so without the filter it sees other grants too.
    own = assert_status(
        call(target, "get", "api/access/grants", query={"user_id": str(target.user_id)}), 200
    )["items"]
    assert {row["id"] for row in own} == set(names_by_id)


def test_grant_list_filters_and_hides_expired_grants(world):
    target = create_actor("filtered")
    active = grant_role_directly(target, "viewer", study_id=world.study_a)
    expired = grant_role_directly(
        target, "viewer", study_id=world.study_b, expires_at=utc_now() - datetime.timedelta(hours=1)
    )
    all_studies = grant_role_directly(target, "exporter", scope="all_studies")
    from_idp = grant_role_directly(
        target, "interviewer", study_id=world.study_a, source=OIDC_SOURCE
    )

    def listed(**filters) -> set:
        rows = req("api/access/grants", q={"user_id": str(target.user_id), **filters})["items"]
        return {uuid.UUID(row["id"]) for row in rows}

    assert listed() == {active, all_studies, from_idp}
    assert listed(study_id=str(world.study_a)) == {active, from_idp}
    assert listed(scope="all_studies") == {all_studies}
    assert listed(source="manual") == {active, all_studies}
    assert listed(include_expired="true") == {active, expired, all_studies, from_idp}
    (expired_row,) = [
        row
        for row in req(
            "api/access/grants", q={"user_id": str(target.user_id), "include_expired": "true"}
        )["items"]
        if row["id"] == str(expired)
    ]
    assert expired_row["is_expired"] is True


def test_every_grant_change_writes_one_audit_event(world):
    target = create_actor("audited")
    admin, study_admin = world.actors["admin"], world.actors["study_admin"]
    created = assert_status(
        _post_grant(
            admin, _grant_body(target, "viewer", study_id=world.study_a, reason="Projektstart")
        ),
        201,
    )
    assert_status(
        call(
            study_admin,
            "delete",
            f"api/access/grants/{created['id']}",
            query={"reason": "Projektende"},
        ),
        204,
    )
    assert_status(_post_grant(admin, _grant_body(target, "exporter", scope="all_studies")), 201)
    first, second, third = _grant_events(target.user_id)
    assert first["action"] == "grant_created"
    assert first["actor_kind"] == "user"
    assert (first["role"], first["scope"], first["source"]) == ("viewer", "study", "manual")
    assert str(first["study_id"]) == str(world.study_a)
    assert first["reason"] == "Projektstart"
    assert first["details"]["user_name"] == target.user_name
    assert first["details"]["grant_id"] == created["id"]
    assert first["details"]["study_key"]
    assert second["action"] == "grant_revoked"
    assert str(second["actor_user_id"]) == str(study_admin.user_id)
    assert second["reason"] == "Projektende"
    assert second["details"]["grant_id"] == created["id"]
    assert third["scope"] == "all_studies"
    assert third["study_id"] is None
    assert "study_key" not in third["details"]


# ── study access list ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "actor_label, study_key, expected",
    [
        ("study_admin", "study_a", 200),
        ("study_admin_legacy", "study_a", 200),
        ("coordinator", "study_a", 200),
        ("user_manager", "study_a", 200),
        ("admin", "study_a", 200),
        ("study_admin_of_d", "study_d", 200),
        ("interviewer", "study_a", 403),
        ("viewer", "study_a", 403),
        ("exporter_all", "study_a", 403),
        ("nobody", "study_a", 404),
    ],
)
def test_study_access_list_needs_access_manage(world, actor_label, study_key, expected):
    response = call(
        world.actors[actor_label], "get", f"api/study/{getattr(world, study_key)}/access"
    )
    if expected == 403:
        assert_refused(
            response, "missing_capability", "access.manage", study_name=world.study_a_name
        )
    elif expected == 404:
        assert_not_found(response)
    else:
        assert_status(response, 200)


def test_study_access_list_shows_everyone_with_access_and_what_the_caller_may_change(world):
    study_id = create_test_study(study_name=unique_name("Access list")).study.id
    study_admin = create_actor("list-study-admin")
    own_grant = grant_role_directly(study_admin, "study_admin", study_id=study_id)
    manual, from_idp, deactivated, expired, all_studies = (
        create_actor(label) for label in ("manual", "from-idp", "deactivated", "expired", "all")
    )
    manual_grant = grant_role_directly(manual, "viewer", study_id=study_id)
    idp_grant = grant_role_directly(from_idp, "viewer", study_id=study_id, source=OIDC_SOURCE)
    deactivated_grant = grant_role_directly(deactivated, "viewer", study_id=study_id)
    set_user_columns_directly(deactivated, deactivated=True)
    grant_role_directly(
        expired, "viewer", study_id=study_id, expires_at=utc_now() - datetime.timedelta(hours=1)
    )
    all_studies_grant = grant_role_directly(all_studies, "exporter", scope="all_studies")

    def rows_as(actor: Actor) -> dict:
        # limit 0: every row, however many instance roles the shared test database holds
        rows = assert_status(
            call(actor, "get", f"api/study/{study_id}/access", query={"limit": 0}), 200
        )["items"]
        for row in rows:
            assert row["user"] is None or "email" not in row["user"]
        return {row["grant_id"]: row for row in rows}

    rows = rows_as(study_admin)
    assert rows[str(manual_grant)]["revocable_by_me"] is True
    assert rows[str(idp_grant)]["revocable_by_me"] is False
    assert rows[str(idp_grant)]["not_revocable_reason"] == "managed_by_idp"
    assert rows[str(deactivated_grant)]["user"]["deactivated"] is True
    assert rows[str(deactivated_grant)]["revocable_by_me"] is True
    assert rows[str(all_studies_grant)]["revocable_by_me"] is False
    assert rows[str(own_grant)]["revocable_by_me"] is True
    assert expired.user_id not in {row["user"]["id"] for row in rows.values() if row["user"]}
    assert all(row["source"] != "open_access" for row in rows.values())
    # instance roles that reach every study are listed too, read only for the study admin
    instance_rows = [row for row in rows.values() if row["scope"] == "instance"]
    assert instance_rows and all(not row["revocable_by_me"] for row in instance_rows)

    admin_rows = rows_as(world.actors["admin"])
    assert admin_rows[str(all_studies_grant)]["revocable_by_me"] is True
    assert admin_rows[str(idp_grant)]["revocable_by_me"] is False


def test_study_access_list_of_an_open_study_has_a_row_for_every_logged_in_user(
    world, close_opened_studies_afterwards
):
    study_id = create_test_study(study_name=unique_name("Open access list")).study.id
    req(f"api/study/{study_id}", method="patch", b={"no_permissions": True})
    close_opened_studies_afterwards.append(study_id)
    rows = assert_status(
        call(world.actors["admin"], "get", f"api/study/{study_id}/access", query={"limit": 0}),
        200,
    )["items"]
    open_rows = [row for row in rows if row["source"] == "open_access"]
    assert sorted(row["role"] for row in open_rows) == ["exporter", "interviewer"]
    for row in open_rows:
        assert row["user"] is None
        assert row["holder_label"] == "Alle angemeldeten Benutzer (offene Studie)"
        assert row["revocable_by_me"] is False
        assert row["not_revocable_reason"] == "open_access"


# ── user directory ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "actor_label, allowed",
    [
        ("admin", True),
        ("user_manager", True),
        ("user_manager_legacy", True),
        ("coordinator", True),
        ("study_admin", True),
        ("study_admin_legacy", True),
        ("study_admin_of_d", True),
        ("viewer", False),
        ("interviewer", False),
        ("exporter_all", False),
        ("nobody", False),
    ],
)
def test_study_staff_and_user_managers_find_users_in_the_directory(world, actor_label, allowed):
    response = call(world.actors[actor_label], "get", "api/user/directory")
    if allowed:
        assert_status(response, 200)
    else:
        assert_refused(response, "missing_capability", "access.manage")


def test_user_directory_needs_a_login():
    assert_status(call(ANONYMOUS, "get", "api/user/directory"), 401)


def test_user_directory_searches_names_but_never_reveals_emails(world):
    prefix = unique_name("dir")
    users = [
        req(
            "api/user",
            method="post",
            b={
                "user_name": f"{prefix}-{suffix}",
                "email": f"{suffix}-mailfragment@test.de",
                **extra,
            },
        )
        for suffix, extra in (
            ("one", {}),
            ("two", {"display_name": "Gemischte Schreibung"}),
            ("three", {}),
        )
    ]
    set_user_columns_directly(Actor("third", uuid.UUID(users[2]["id"]), None), deactivated=True)
    study_admin = world.actors["study_admin"]

    def directory(**query) -> dict:
        return assert_status(call(study_admin, "get", "api/user/directory", query=query), 200)

    found = directory(q=prefix)
    assert found["total_count"] == 3
    for item in found["items"]:
        assert set(item) == {"id", "user_name", "display_name", "deactivated"}
    assert [item["deactivated"] for item in found["items"]] == [
        False,
        True,
        False,
    ]  # one, three, two
    first_page = directory(q=prefix, limit=2, offset=0)["items"]
    second_page = directory(q=prefix, limit=2, offset=2)["items"]
    assert len(first_page) == 2 and len(second_page) == 1
    assert {item["id"] for item in first_page}.isdisjoint({item["id"] for item in second_page})
    assert [item["id"] for item in directory(q="gemischte SCHREIBUNG")["items"]] == [users[1]["id"]]
    assert directory(q="mailfragment")["total_count"] == 0


def test_bootstrap_admin_holds_its_admin_role_from_the_configuration():
    instance_roles = req("api/user/me/access")["instance"]["roles"]
    [config_admin] = [
        role for role in instance_roles if (role["role"], role["source"]) == ("admin", "config")
    ]
    assert config_admin["grant_id"] and config_admin["expires_at"] is None
    refusal = req(
        f"api/access/grants/{config_admin['grant_id']}",
        method="delete",
        tolerated_error_codes=[409],
    )
    assert refusal["reason"] == "managed_by_config", refusal
    assert refusal["detail"]
    assert config_admin in req("api/user/me/access")["instance"]["roles"]
