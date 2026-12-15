"""Who may see, create, configure and clone studies, change their events and manage access.

Live server. The studies and actors are built once per module:

* A: closed, two events, one interview of proband P; B: closed, one empty event;
  D: deactivated after its setup; N: opened for this module, closed again at the end.
* Actors: admin, user manager, study coordinator, study admin of A and D, interviewer of A
  and D, viewer of A, exporter of A, exporter of all studies, a user without any grant.
"""

import datetime
import uuid
from dataclasses import dataclass
from typing import Dict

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
    give_old_study_flags,
    give_old_user_manager_role,
    grant_role_directly,
    unique_name,
)
from utils import create_test_study, medlogserver_config, req

PROBAND = "access-p1"


@dataclass
class StudyInfo:
    id: uuid.UUID
    name: str
    event_ids: list


@dataclass
class World:
    studies: Dict[str, StudyInfo]
    actors: Dict[str, Actor]


def _study(label: str, events: int) -> StudyInfo:
    name = unique_name(f"Access {label}")
    data = create_test_study(study_name=name, with_events=events)
    return StudyInfo(
        id=data.study.id,
        name=name,
        event_ids=[event_container.event.id for event_container in data.events],
    )


@pytest.fixture(scope="module")
def world():
    studies = {
        "A": _study("A", 2),
        "B": _study("B", 1),
        "D": _study("D", 2),
        "N": _study("N", 1),
    }
    req(
        f"api/study/{studies['A'].id}/event/{studies['A'].event_ids[0]}/interview",
        method="post",
        b={"proband_external_id": PROBAND, "proband_has_taken_meds": False},
    )
    actors = {"admin": admin_actor()}
    for label in (
        "user_manager",
        "coordinator",
        "study_admin",
        "interviewer",
        "viewer",
        "exporter",
        "exporter_all",
        "nobody",
        "study_admin_of_d_only",
    ):
        actors[label] = create_actor(label)
    give_old_user_manager_role(actors["user_manager"])
    grant_role_directly(actors["coordinator"], "study_coordinator", scope="instance")
    for study in ("A", "D"):
        give_old_study_flags(actors["study_admin"], studies[study].id, is_study_admin=True)
        give_old_study_flags(actors["interviewer"], studies[study].id, is_study_interviewer=True)
    give_old_study_flags(actors["study_admin_of_d_only"], studies["D"].id, is_study_admin=True)
    give_old_study_flags(actors["viewer"], studies["A"].id, is_study_viewer=True)
    grant_role_directly(actors["exporter"], "exporter", study_id=studies["A"].id)
    grant_role_directly(actors["exporter_all"], "exporter", scope="all_studies")
    req(f"api/study/{studies['D'].id}", method="patch", b={"deactivated": True})
    # Fail every test at once if directly written grants do not reach the server.
    response = call(actors["coordinator"], "get", f"api/study/{studies['A'].id}/event")
    assert response.status_code == 200, (
        "grants written to the database are not visible to the server"
    )
    # Opened last and closed in `finally`: an open study left behind gives every user data
    # rights in the rest of the session.
    req(f"api/study/{studies['N'].id}", method="patch", b={"no_permissions": True})
    try:
        yield World(studies=studies, actors=actors)
    finally:
        req(f"api/study/{studies['N'].id}", method="patch", b={"no_permissions": False})


def _listed_study_ids(actor: Actor, show_deactivated: bool) -> set:
    body = assert_status(
        call(
            actor,
            "get",
            "api/study",
            query={"limit": 10000, "show_deactived": show_deactivated},
        ),
        200,
        actor.label,
    )
    return {item["id"] for item in body["items"]}


@pytest.mark.parametrize(
    "actor_label, visible",
    [
        ("admin", "ABDN"),
        ("user_manager", "ABDN"),
        ("coordinator", "ABDN"),
        ("exporter_all", "ABDN"),
        ("study_admin", "ADN"),
        ("interviewer", "ADN"),
        ("exporter", "AN"),
        ("viewer", "AN"),
        ("nobody", "N"),
    ],
)
def test_study_list_shows_each_caller_the_studies_it_can_view(world, actor_label, visible):
    actor = world.actors[actor_label]
    with_deactivated = _listed_study_ids(actor, show_deactivated=True)
    without_deactivated = _listed_study_ids(actor, show_deactivated=False)
    for label, study in world.studies.items():
        expected = label in visible
        assert (str(study.id) in with_deactivated) == expected, (actor_label, label)
        if label == "D":
            assert str(study.id) not in without_deactivated, actor_label
        else:
            assert (str(study.id) in without_deactivated) == expected, (actor_label, label)


@pytest.mark.parametrize("actor_label", ["admin", "coordinator"])
def test_admin_and_coordinator_create_a_study_with_the_default_open_access(world, actor_label):
    created = assert_status(
        call(
            world.actors[actor_label],
            "post",
            "api/study",
            body={"display_name": unique_name("Access created"), "no_permissions": False},
        ),
        200,
        actor_label,
    )
    assert created["no_permissions"] is False


@pytest.mark.parametrize(
    "actor_label", ["study_admin", "user_manager", "interviewer", "exporter_all", "nobody"]
)
def test_creating_a_study_needs_study_create(world, actor_label):
    name = unique_name("Access refused")
    response = call(world.actors[actor_label], "post", "api/study", body={"display_name": name})
    assert_refused(response, "missing_capability", "study.create", context=actor_label)
    listed = req("api/study", q={"limit": 10000})["items"]
    assert name not in [study["display_name"] for study in listed]


def test_only_admin_creates_a_study_with_open_access_other_than_the_default(world):
    assert medlogserver_config.APP_STUDY_PERMISSION_SYSTEM_DISABLED_BY_DEFAULT is False
    response = call(
        world.actors["coordinator"],
        "post",
        "api/study",
        body={"display_name": unique_name("Access open"), "no_permissions": True},
    )
    assert_refused(response, "missing_capability", "access.grant_global")
    opened = assert_status(
        call(
            world.actors["admin"],
            "post",
            "api/study",
            body={"display_name": unique_name("Access open"), "no_permissions": True},
        ),
        200,
    )
    assert opened["no_permissions"] is True
    req(f"api/study/{opened['id']}", method="patch", b={"no_permissions": False})


def test_coordinator_clones_visible_studies_also_deactivated_ones(world):
    for source in ("A", "D"):
        clone = assert_status(
            call(
                world.actors["coordinator"],
                "post",
                f"api/study/{world.studies[source].id}/clone",
                body={"display_name": unique_name(f"Access clone of {source}")},
            ),
            200,
            source,
        )
        assert clone["deactivated"] is False


def test_clone_by_non_admin_resets_open_access_to_the_config_default(world):
    clone = assert_status(
        call(
            world.actors["coordinator"],
            "post",
            f"api/study/{world.studies['N'].id}/clone",
            body={"display_name": unique_name("Access clone of N")},
        ),
        200,
    )
    assert clone["no_permissions"] is False
    assert clone["id"] not in _listed_study_ids(world.actors["nobody"], show_deactivated=True)


@pytest.mark.parametrize(
    "actor_label, source, expected",
    [
        ("study_admin", "A", "study.create"),
        ("user_manager", "A", "study.create"),
        ("nobody", "N", "study.create"),
        ("study_admin", "B", 404),
        ("nobody", "A", 404),
    ],
)
def test_cloning_needs_study_view_on_the_source_and_study_create(
    world, actor_label, source, expected
):
    response = call(
        world.actors[actor_label],
        "post",
        f"api/study/{world.studies[source].id}/clone",
        body={"display_name": unique_name("Access clone refused")},
    )
    if expected == 404:
        assert_not_found(response, actor_label)
    else:
        assert_refused(response, "missing_capability", expected, context=actor_label)


@pytest.mark.parametrize(
    "actor_label, study, expected",
    [
        ("admin", "A", 200),
        ("study_admin", "A", 200),
        ("coordinator", "A", 200),
        ("interviewer", "A", "study.configure"),
        ("viewer", "A", "study.configure"),
        ("exporter", "A", "study.configure"),
        ("exporter_all", "A", "study.configure"),
        ("user_manager", "A", "study.configure"),
        ("nobody", "A", 404),
        ("nobody", "N", "study.configure"),
    ],
)
def test_study_settings_need_study_configure(world, actor_label, study, expected):
    target = world.studies[study]
    example = unique_name("EX")
    response = call(
        world.actors[actor_label],
        "patch",
        f"api/study/{target.id}",
        body={"proband_external_id_example": example},
    )
    if expected == 200:
        assert assert_status(response, 200)["proband_external_id_example"] == example
    elif expected == 404:
        assert_not_found(response)
    else:
        assert_refused(response, "missing_capability", expected, study_name=target.name)


def test_open_access_toggle_needs_study_open_access(world):
    study = _study("toggle", 0)
    owner = world.actors["study_admin"]
    give_old_study_flags(owner, study.id, is_study_admin=True)
    coordinator = world.actors["coordinator"]
    response = call(coordinator, "patch", f"api/study/{study.id}", body={"no_permissions": True})
    assert_refused(response, "missing_capability", "study.open_access")
    # resending the stored value is no toggle
    assert_status(
        call(
            coordinator,
            "patch",
            f"api/study/{study.id}",
            body={"display_name": unique_name("Access toggle"), "no_permissions": False},
        ),
        200,
    )
    opened = call(owner, "patch", f"api/study/{study.id}", body={"no_permissions": True})
    assert assert_status(opened, 200)["no_permissions"] is True
    closed = call(
        world.actors["admin"], "patch", f"api/study/{study.id}", body={"no_permissions": False}
    )
    assert assert_status(closed, 200)["no_permissions"] is False


@pytest.mark.parametrize("actor_label", ["coordinator", "study_admin"])
def test_deactivated_study_can_be_reactivated_by_study_configure_holders(world, actor_label):
    study = _study("reactivate", 0)
    give_old_study_flags(world.actors["study_admin"], study.id, is_study_admin=True)
    give_old_study_flags(world.actors["interviewer"], study.id, is_study_interviewer=True)
    req(f"api/study/{study.id}", method="patch", b={"deactivated": True})
    refused = call(
        world.actors["interviewer"], "patch", f"api/study/{study.id}", body={"deactivated": False}
    )
    assert_refused(refused, "missing_capability", "study.configure")
    reactivated = call(
        world.actors[actor_label], "patch", f"api/study/{study.id}", body={"deactivated": False}
    )
    assert assert_status(reactivated, 200)["deactivated"] is False


STUDY_VIEW_HOLDERS_ON_A = [
    "admin",
    "user_manager",
    "coordinator",
    "exporter_all",
    "study_admin",
    "interviewer",
    "exporter",
    "viewer",
]


@pytest.mark.parametrize("actor_label", STUDY_VIEW_HOLDERS_ON_A + ["nobody"])
def test_study_view_routes_answer_every_role_with_study_view(world, actor_label):
    actor = world.actors[actor_label]
    study_id = world.studies["A"].id
    responses = [
        call(actor, "get", f"api/study/{study_id}/event"),
        call(
            actor,
            "post",
            f"api/study/{study_id}/proband-external-id/validate",
            body={"proband_external_id": "X1"},
        ),
        call(actor, "get", f"api/study/{study_id}/permissions/me"),
    ]
    for response in responses:
        if actor_label == "nobody":
            assert_not_found(response, response.url)
        else:
            assert_status(response, 200, f"{actor_label} {response.url}")


def test_deactivated_and_open_studies_stay_visible_to_study_view_holders(world):
    for actor_label, study in (("coordinator", "D"), ("interviewer", "D"), ("nobody", "N")):
        response = call(
            world.actors[actor_label], "get", f"api/study/{world.studies[study].id}/event"
        )
        assert_status(response, 200, f"{actor_label} on {study}")


@pytest.mark.parametrize(
    "actor_label, allowed",
    [
        ("admin", True),
        ("coordinator", True),
        ("study_admin_of_d_only", True),
        ("interviewer", False),
        ("viewer", False),
        ("exporter", False),
        ("exporter_all", False),
        ("user_manager", False),
        ("nobody", False),
    ],
)
def test_pattern_check_needs_study_configure_on_any_study(world, actor_label, allowed):
    response = call(
        world.actors[actor_label],
        "post",
        "api/proband-external-id/validate-pattern",
        body={"pattern": "^[A-Z]{3}[0-9]{4}$", "sample": "AAA1111"},
    )
    if allowed:
        assert assert_status(response, 200)["valid"] is True
    else:
        assert_refused(response, "missing_capability", "study.configure", context=actor_label)


@pytest.mark.parametrize("actor_label", ["coordinator", "study_admin", "user_manager", "nobody"])
def test_deleting_a_study_stays_admin_only(world, actor_label):
    response = call(world.actors[actor_label], "delete", f"api/study/{world.studies['A'].id}")
    assert_refused(response, "missing_capability", "system.manage", context=actor_label)
    assert_status(call(world.actors["admin"], "delete", f"api/study/{world.studies['A'].id}"), 501)


@pytest.mark.parametrize(
    "actor_label, study, expected",
    [
        ("admin", "A", 200),
        ("study_admin", "A", 200),
        ("interviewer", "A", 200),
        ("viewer", "A", 200),
        ("exporter", "A", 200),
        ("exporter_all", "A", 200),
        ("user_manager", "A", "data.read"),
        ("coordinator", "A", "data.read"),
        ("nobody", "A", 404),
        ("nobody", "N", 200),
        ("user_manager", "N", 200),
        ("interviewer", "D", 200),
    ],
)
def test_per_proband_event_list_needs_data_read(world, actor_label, study, expected):
    response = call(
        world.actors[actor_label],
        "get",
        f"api/study/{world.studies[study].id}/proband/{PROBAND}/event",
    )
    if expected == 200:
        items = assert_status(response, 200)["items"]
        if study == "A":
            counts = {item["id"]: item["proband_interview_count"] for item in items}
            assert counts[str(world.studies["A"].event_ids[0])] == 1
    elif expected == 404:
        assert_not_found(response)
    else:
        assert_refused(
            response, "missing_capability", expected, study_name=world.studies[study].name
        )


def _event_requests(study: StudyInfo, event_id, name_suffix: str):
    # event names allow letters, digits, blanks and dashes only
    name_suffix = name_suffix.replace("_", "-")
    return [
        ("post", f"api/study/{study.id}/event", {"name": unique_name(f"New {name_suffix}")}),
        (
            "patch",
            f"api/study/{study.id}/event/{event_id}",
            {"name": unique_name(f"Renamed {name_suffix}")},
        ),
        ("post", f"api/study/{study.id}/event/order", [str(event_id)]),
        ("delete", f"api/study/{study.id}/event/{event_id}", None),
    ]


@pytest.mark.parametrize("actor_label", ["admin", "study_admin", "coordinator"])
def test_study_configure_holders_change_events(world, actor_label):
    study = world.studies["A"]
    event = req(f"api/study/{study.id}/event", method="post", b={"name": unique_name("Scratch")})
    expected = [200, 200, 200, 204]
    for (method, path, body), status in zip(
        _event_requests(study, event["id"], actor_label), expected
    ):
        assert_status(call(world.actors[actor_label], method, path, body=body), status, path)


@pytest.mark.parametrize(
    "actor_label, study, expected",
    [
        ("interviewer", "A", "study.configure"),
        ("viewer", "A", "study.configure"),
        ("exporter", "A", "study.configure"),
        ("exporter_all", "A", "study.configure"),
        ("user_manager", "A", "study.configure"),
        ("nobody", "A", 404),
        ("nobody", "N", "study.configure"),
    ],
)
def test_event_changes_need_study_configure(world, actor_label, study, expected):
    target = world.studies[study]
    event_id = target.event_ids[0]
    before = req(f"api/study/{target.id}/event")["items"]
    for method, path, body in _event_requests(target, event_id, actor_label):
        response = call(world.actors[actor_label], method, path, body=body)
        if expected == 404:
            assert_not_found(response, path)
        else:
            assert_refused(response, "missing_capability", expected, context=f"{method} {path}")
    assert req(f"api/study/{target.id}/event")["items"] == before


@pytest.mark.parametrize(
    "actor_label, reason",
    [
        ("admin", "study_deactivated"),
        ("coordinator", "study_deactivated"),
        ("study_admin", "study_deactivated"),
        ("interviewer", "missing_capability"),
    ],
)
def test_event_changes_on_a_deactivated_study_answer_study_deactivated(world, actor_label, reason):
    study = world.studies["D"]
    before = req(f"api/study/{study.id}/event")["items"]
    for method, path, body in _event_requests(study, study.event_ids[0], actor_label):
        response = call(world.actors[actor_label], method, path, body=body)
        if reason == "study_deactivated":
            refusal = assert_refused(response, reason, study_name=study.name, context=path)
            assert refusal["study_deactivated"] is True
            assert "missing_capability" not in refusal
        else:
            assert_refused(response, reason, "study.configure", context=path)
    assert req(f"api/study/{study.id}/event")["items"] == before


@pytest.mark.parametrize("actor_label", ["study_admin", "admin"])
def test_event_of_another_study_can_not_be_deleted_through_this_study(world, actor_label):
    path_study = world.studies["A"]
    for other in ("B", "D"):
        event_id = world.studies[other].event_ids[0]
        response = call(
            world.actors[actor_label], "delete", f"api/study/{path_study.id}/event/{event_id}"
        )
        assert_not_found(response, other)
        listed = [item["id"] for item in req(f"api/study/{world.studies[other].id}/event")["items"]]
        assert str(event_id) in listed


def test_event_of_another_study_can_not_be_changed_through_this_study(world):
    path_study = world.studies["A"]
    for other in ("B", "D"):
        event_id = world.studies[other].event_ids[0]
        before = req(f"api/study/{world.studies[other].id}/event")["items"]
        response = call(
            world.actors["study_admin"],
            "patch",
            f"api/study/{path_study.id}/event/{event_id}",
            body={"name": "Renamed through another study"},
        )
        assert_not_found(response, other)
        assert req(f"api/study/{world.studies[other].id}/event")["items"] == before


@pytest.mark.parametrize("actor_label", ["study_admin", "admin"])
def test_reordering_refuses_event_ids_of_another_study(world, actor_label):
    studies = world.studies
    before = {label: req(f"api/study/{studies[label].id}/event")["items"] for label in "ABD"}
    for body in (
        [
            str(studies["A"].event_ids[1]),
            str(studies["A"].event_ids[0]),
            str(studies["B"].event_ids[0]),
        ],
        [str(studies["A"].event_ids[0]), str(studies["D"].event_ids[0])],
    ):
        response = call(
            world.actors[actor_label], "post", f"api/study/{studies['A'].id}/event/order", body=body
        )
        assert_not_found(response, str(body))
    for label in "ABD":
        assert req(f"api/study/{studies[label].id}/event")["items"] == before[label], label


@pytest.mark.parametrize(
    "actor_label, study, expected",
    [
        ("admin", "A", 200),
        ("user_manager", "A", 200),
        ("study_admin", "A", 200),
        ("coordinator", "A", 200),
        ("interviewer", "A", "access.manage"),
        ("viewer", "A", "access.manage"),
        ("exporter", "A", "access.manage"),
        ("exporter_all", "A", "access.manage"),
        ("nobody", "A", 404),
        ("nobody", "N", "access.manage"),
    ],
)
def test_permission_list_and_lookup_need_access_manage(world, actor_label, study, expected):
    target = world.studies[study]
    actor = world.actors[actor_label]
    for path in (
        f"api/study/{target.id}/permissions",
        f"api/study/{target.id}/permissions/{world.actors['interviewer'].user_id}",
    ):
        response = call(actor, "get", path)
        if expected == 200:
            # the interviewer has no row on N; on A every lookup finds the row
            assert_status(response, 200, path)
        elif expected == 404:
            assert_not_found(response, path)
        else:
            assert_refused(response, "missing_capability", expected, context=path)


@pytest.mark.parametrize("actor_label", ["admin", "user_manager", "study_admin", "coordinator"])
def test_access_managers_give_and_take_study_rights(world, actor_label):
    study = world.studies["A"]
    target = create_actor("target")
    path = f"api/study/{study.id}/permissions/{target.user_id}"
    actor = world.actors[actor_label]
    assert_status(call(actor, "put", path, body={"is_study_viewer": True}), 200, "grant")
    assert_status(call(target, "get", f"api/study/{study.id}/event"), 200, "after grant")
    assert_status(call(actor, "delete", path), 204, "revoke")
    assert_not_found(call(target, "get", f"api/study/{study.id}/event"), "after revoke")


@pytest.mark.parametrize(
    "actor_label, expected",
    [
        ("interviewer", "access.manage"),
        ("viewer", "access.manage"),
        ("exporter_all", "access.manage"),
        ("nobody", 404),
    ],
)
def test_giving_study_rights_needs_access_manage(world, actor_label, expected):
    study = world.studies["A"]
    target = create_actor("target")
    response = call(
        world.actors[actor_label],
        "put",
        f"api/study/{study.id}/permissions/{target.user_id}",
        body={"is_study_admin": True},
    )
    if expected == 404:
        assert_not_found(response)
    else:
        assert_refused(response, "missing_capability", expected)
    assert_not_found(call(target, "get", f"api/study/{study.id}/event"))


@pytest.mark.parametrize("actor_label", ["user_manager", "coordinator", "study_admin", "admin"])
def test_nobody_grants_study_rights_to_themselves(world, actor_label):
    actor = world.actors[actor_label]
    study = world.studies["A"]
    user_id = actor.user_id or req("api/user/me")["id"]
    response = call(
        actor,
        "put",
        f"api/study/{study.id}/permissions/{user_id}",
        body={"is_study_admin": True, "is_study_interviewer": True},
    )
    assert_refused(response, "self_action")
    if actor_label == "user_manager":
        # still without study setup and data
        refused = call(
            actor, "post", f"api/study/{study.id}/event", body={"name": unique_name("UM")}
        )
        assert_refused(refused, "missing_capability", "study.configure")
        refused = call(actor, "get", f"api/study/{study.id}/proband/{PROBAND}/event")
        assert_refused(refused, "missing_capability", "data.read")


def test_study_rights_go_only_to_existing_active_users(world):
    study = world.studies["A"]
    deactivated = create_actor("deactivated")
    req(f"api/user/{deactivated.user_id}/deactivated", method="put", b={"deactivated": True})
    for user_id in (uuid.uuid4(), deactivated.user_id):
        for actor_label in ("admin", "study_admin"):
            response = call(
                world.actors[actor_label],
                "put",
                f"api/study/{study.id}/permissions/{user_id}",
                body={"is_study_viewer": True},
            )
            assert_status(response, 422, f"{actor_label} -> {user_id}")
    rows = req(f"api/study/{study.id}/permissions", q={"limit": 10000})["items"]
    assert str(deactivated.user_id) not in [row["user_id"] for row in rows]


def test_permission_field_list_needs_only_login(world):
    assert_status(call(world.actors["nobody"], "get", "api/study/permissions/available"), 200)
    assert_status(call(ANONYMOUS, "get", "api/study/permissions/available"), 401)


def test_hidden_study_answers_like_a_missing_study(world):
    """No study.view: 404 exactly like an unknown study, never 401 or 403."""
    cases = [
        (world.actors["nobody"], world.studies["A"]),
        (world.actors["interviewer"], world.studies["B"]),
    ]
    for actor, study in cases:
        event_id = study.event_ids[0]
        for study_id in (study.id, uuid.uuid4()):
            requests_to_make = [
                ("get", f"api/study/{study_id}/event", None),
                ("post", f"api/study/{study_id}/event", {"name": "Hidden"}),
                ("patch", f"api/study/{study_id}/event/{event_id}", {"name": "Hidden"}),
                ("delete", f"api/study/{study_id}/event/{event_id}", None),
                ("post", f"api/study/{study_id}/event/order", [str(event_id)]),
                ("get", f"api/study/{study_id}/proband/{PROBAND}/event", None),
                ("patch", f"api/study/{study_id}", {"proband_external_id_example": "X"}),
                (
                    "post",
                    f"api/study/{study_id}/proband-external-id/validate",
                    {"proband_external_id": "X"},
                ),
                ("post", f"api/study/{study_id}/clone", {"display_name": unique_name("Hidden")}),
                ("get", f"api/study/{study_id}/permissions", None),
                ("get", f"api/study/{study_id}/permissions/me", None),
                ("get", f"api/study/{study_id}/permissions/{uuid.uuid4()}", None),
                (
                    "put",
                    f"api/study/{study_id}/permissions/{uuid.uuid4()}",
                    {"is_study_viewer": True},
                ),
                ("delete", f"api/study/{study_id}/permissions/{uuid.uuid4()}", None),
            ]
            for method, path, body in requests_to_make:
                response = call(actor, method, path, body=body)
                assert_not_found(response, f"{actor.label} {method} {path}")
                assert response.json()["detail"] == f"Study with id {study_id} does not exist."


def test_refusal_names_the_missing_capability_and_the_roles_providing_it(world):
    study = world.studies["A"]
    response = call(
        world.actors["interviewer"],
        "patch",
        f"api/study/{study.id}",
        body={"proband_external_id_example": "X"},
    )
    refusal = assert_refused(
        response, "missing_capability", "study.configure", study_name=study.name
    )
    assert set(refusal["roles_providing_it"]) == {
        "Studienleitung",
        "Studienkoordination",
        "Administration",
    }


@pytest.mark.parametrize("hours, visible", [(-1, False), (1, True)])
def test_expired_grant_gives_no_access_to_the_study(world, hours, visible):
    study = world.studies["A"]
    actor = create_actor("expiring")
    grant_role_directly(
        actor,
        "viewer",
        study_id=study.id,
        expires_at=datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        + datetime.timedelta(hours=hours),
    )
    response = call(actor, "get", f"api/study/{study.id}/event")
    if visible:
        assert_status(response, 200)
    else:
        assert_not_found(response)
    assert (str(study.id) in _listed_study_ids(actor, show_deactivated=False)) == visible
