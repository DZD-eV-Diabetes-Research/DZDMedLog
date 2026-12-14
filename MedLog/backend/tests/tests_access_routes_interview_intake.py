"""Who may read, enter, change and delete interviews and intakes.

Live server. Built once per module:

* A: two events; the interviewer entered interview I1 (event 1, proband P) with intake K1.
* B: one interview with intake (entered by admin). D: the same, deactivated afterwards.
* Actors: admin, study admin of A and D, interviewer of A and D (creator of I1), a second
  interviewer of A, viewer of A, exporter of A, exporter of all studies, user manager,
  study coordinator, a user without any grant.
"""

import uuid
from dataclasses import dataclass

import pytest
from medlogserver.access.capabilities import Capability
from medlogserver.access.errors import role_labels_providing
from medlogserver.config import Config

from access_test_helpers import (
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
    intake_body,
    pretend_interview_was_entered_hours_ago,
    unique_name,
)
from utils import create_test_study, req

PROBAND = "access-ii-p1"
WINDOW_HOURS = Config().INTERVIEW_SELF_DELETE_WINDOW_HOURS


@dataclass
class StudyObjects:
    id: uuid.UUID
    name: str
    event_ids: list[uuid.UUID]
    interview_id: uuid.UUID = None
    intake_id: uuid.UUID = None


@dataclass
class World:
    studies: dict[str, StudyObjects]
    actors: dict[str, Actor]


def _study(label: str, events: int = 1) -> StudyObjects:
    name = unique_name(f"Access II {label}")
    data = create_test_study(study_name=name, with_events=events)
    return StudyObjects(
        id=data.study.id, name=name, event_ids=[container.event.id for container in data.events]
    )


def _enter_interview(actor: Actor, study: StudyObjects, proband: str, event_index: int = 0):
    body = {"proband_external_id": proband, "proband_has_taken_meds": True}
    path = f"api/study/{study.id}/event/{study.event_ids[event_index]}/interview"
    return assert_status(call(actor, "post", path, body=body), 200, "enter interview")


def _add_intake(actor: Actor, study: StudyObjects, interview_id) -> dict:
    path = f"api/study/{study.id}/interview/{interview_id}/intake"
    return assert_status(call(actor, "post", path, body=intake_body()), 200, "add intake")


def _interview_path(study: StudyObjects, interview_id=None, event_index: int = 0) -> str:
    return (
        f"api/study/{study.id}/event/{study.event_ids[event_index]}/interview/"
        f"{interview_id or study.interview_id}"
    )


def _intake_path(study: StudyObjects, interview_id=None, intake_id=None) -> str:
    return (
        f"api/study/{study.id}/interview/{interview_id or study.interview_id}/intake/"
        f"{intake_id or study.intake_id}"
    )


@pytest.fixture(scope="module")
def world():
    studies = {"A": _study("A", 2), "B": _study("B", 2), "D": _study("D", 2), "N": _study("N")}
    actors = {"admin": admin_actor()}
    for label in (
        "study_admin",
        "interviewer",
        "interviewer2",
        "viewer",
        "exporter",
        "exporter_all",
        "user_manager",
        "coordinator",
        "nobody",
    ):
        actors[label] = create_actor(label)
    for study in ("A", "D"):
        give_old_study_flags(actors["study_admin"], studies[study].id, is_study_admin=True)
        give_old_study_flags(actors["interviewer"], studies[study].id, is_study_interviewer=True)
    give_old_study_flags(actors["interviewer2"], studies["A"].id, is_study_interviewer=True)
    give_old_study_flags(actors["viewer"], studies["A"].id, is_study_viewer=True)
    give_old_user_manager_role(actors["user_manager"])
    grant_role_directly(actors["exporter"], "exporter", study_id=studies["A"].id)
    grant_role_directly(actors["exporter_all"], "exporter", scope="all_studies")
    grant_role_directly(actors["coordinator"], "study_coordinator", scope="instance")
    for label, creator in (("A", "interviewer"), ("B", "admin"), ("D", "interviewer")):
        study = studies[label]
        study.interview_id = _enter_interview(actors[creator], study, PROBAND)["id"]
        study.intake_id = _add_intake(actors[creator], study, study.interview_id)["id"]
    req(f"api/study/{studies['D'].id}", method="patch", b={"deactivated": True})
    yield World(studies=studies, actors=actors)


def _read_paths(study: StudyObjects) -> list[str]:
    base = f"api/study/{study.id}"
    proband = f"{base}/proband/{PROBAND}"
    return [
        f"{base}/interview",
        f"{base}/event/{study.event_ids[0]}/interview",
        _interview_path(study),
        f"{proband}/interview",
        f"{proband}/interview/last",
        f"{proband}/interview/current",
        _intake_path(study),
        f"{proband}/intake",
        f"{proband}/intake/details",
        f"{proband}/interview/last/intake",
        f"{proband}/interview/last/intake/details",
        f"{proband}/interview/current/intake",
        f"{proband}/interview/current/intake/details",
        f"{base}/interview/{study.interview_id}/intake",
    ]


@pytest.mark.parametrize(
    "actor_label, expected",
    [
        ("admin", 200),
        ("study_admin", 200),
        ("interviewer", 200),
        ("viewer", 200),
        ("exporter", 200),
        ("exporter_all", 200),
        ("user_manager", "data.read"),
        ("coordinator", "data.read"),
        ("nobody", 404),
    ],
)
def test_interview_and_intake_reads_require_data_read(world, actor_label, expected):
    study = world.studies["A"]
    for path in _read_paths(study):
        response = call(world.actors[actor_label], "get", path)
        if expected == 200:
            # last and current answer 204 when no such interview exists
            assert response.status_code in (200, 204), f"{path}: {response.text[:300]}"
        elif expected == 404:
            assert_not_found(response, path)
        else:
            assert_refused(
                response, "missing_capability", expected, study_name=study.name, context=path
            )


def test_user_manager_can_not_read_study_data_of_closed_studies(world):
    study = world.studies["A"]
    for path in _read_paths(study)[:1] + [
        _intake_path(study),
        f"api/study/{study.id}/proband/{PROBAND}/intake/details",
    ]:
        refusal = assert_refused(
            call(world.actors["user_manager"], "get", path),
            "missing_capability",
            "data.read",
            study_name=study.name,
        )
        assert "Benutzerverwaltung" not in refusal["roles_providing_it"]


def _write_requests(study: StudyObjects, proband: str):
    return [
        (
            "post",
            f"api/study/{study.id}/event/{study.event_ids[1]}/interview",
            {"proband_external_id": proband, "proband_has_taken_meds": True},
        ),
        ("patch", _interview_path(study), {"proband_has_taken_meds": True}),
        ("post", f"api/study/{study.id}/interview/{study.interview_id}/intake", intake_body()),
        ("patch", _intake_path(study), intake_body()),
    ]


@pytest.mark.parametrize(
    "actor_label, expected",
    [
        ("admin", 200),
        ("study_admin", 200),
        ("interviewer", 200),
        ("interviewer2", 200),
        ("exporter", "data.write"),
        ("exporter_all", "data.write"),
        ("viewer", "data.write"),
        ("user_manager", "data.write"),
        ("coordinator", "data.write"),
        ("nobody", 404),
    ],
)
def test_interview_and_intake_writes_require_data_write(world, actor_label, expected):
    study = world.studies["A"]
    for method, path, body in _write_requests(study, unique_name("P")):
        response = call(world.actors[actor_label], method, path, body=body)
        if expected == 200:
            assert_status(response, 200, f"{method} {path}")
        elif expected == 404:
            assert_not_found(response, path)
        else:
            assert_refused(
                response, "missing_capability", expected, study_name=study.name, context=path
            )


@pytest.mark.parametrize(
    "actor_label, reason",
    [
        ("admin", "study_deactivated"),
        ("study_admin", "study_deactivated"),
        ("interviewer", "study_deactivated"),
        ("coordinator", "missing_capability"),
    ],
)
def test_interview_and_intake_writes_on_deactivated_study_name_the_deactivation(
    world, actor_label, reason
):
    study = world.studies["D"]
    requests_to_make = _write_requests(study, unique_name("P"))
    requests_to_make += [
        ("delete", _interview_path(study), None),
        ("delete", _intake_path(study), None),
    ]
    for method, path, body in requests_to_make:
        response = call(world.actors[actor_label], method, path, body=body)
        if reason == "study_deactivated":
            refusal = assert_refused(
                response, reason, study_name=study.name, context=f"{method} {path}"
            )
            assert refusal["study_deactivated"] is True
            assert "missing_capability" not in refusal
        else:
            assert_refused(response, reason, "data.write", context=f"{method} {path}")
    assert_status(
        call(world.actors["admin"], "get", _intake_path(study)), 200, "intake still there"
    )


@pytest.mark.parametrize("actor_label", ["interviewer", "exporter_all", "admin"])
def test_interviews_and_intakes_stay_readable_on_deactivated_study(world, actor_label):
    study = world.studies["D"]
    for path in (
        f"api/study/{study.id}/interview",
        _interview_path(study),
        f"api/study/{study.id}/interview/{study.interview_id}/intake",
    ):
        assert_status(call(world.actors[actor_label], "get", path), 200, path)


def _all_routes(study: StudyObjects):
    reads = [("get", path, None) for path in _read_paths(study)]
    writes = _write_requests(study, unique_name("P"))
    deletes = [("delete", _interview_path(study), None), ("delete", _intake_path(study), None)]
    return reads + writes + deletes


def test_every_interview_and_intake_route_answers_404_without_study_view(world):
    cases = [
        (world.actors["nobody"], world.studies["A"]),
        (world.actors["interviewer"], world.studies["B"]),
    ]
    for actor, study in cases:
        for method, path, body in _all_routes(study):
            response = call(actor, method, path, body=body)
            assert_not_found(response, f"{actor.label} {method} {path}")
            assert response.json()["detail"] == f"Study with id {study.id} does not exist."
    assert_status(call(world.actors["admin"], "get", _intake_path(world.studies["B"])), 200)


def test_caller_without_data_read_learns_nothing_about_object_existence(world):
    study = world.studies["A"]
    unknown = uuid.uuid4()
    for path in (
        f"api/study/{study.id}/event/{study.event_ids[0]}/interview",
        _interview_path(study),
        f"api/study/{study.id}/interview/{study.interview_id}/intake",
        _intake_path(study),
        f"api/study/{study.id}/event/{unknown}/interview",
        _interview_path(study, interview_id=unknown),
        f"api/study/{study.id}/interview/{unknown}/intake",
        _intake_path(study, intake_id=unknown),
    ):
        assert_refused(
            call(world.actors["coordinator"], "get", path),
            "missing_capability",
            "data.read",
            context=path,
        )


@pytest.mark.parametrize("actor_label", ["interviewer", "admin"])
def test_interview_list_of_event_from_other_study_answers_404(world, actor_label):
    study = world.studies["A"]
    for event_id in (world.studies["B"].event_ids[0], uuid.uuid4()):
        response = call(
            world.actors[actor_label], "get", f"api/study/{study.id}/event/{event_id}/interview"
        )
        assert_not_found(response, str(event_id))


@pytest.mark.parametrize("actor_label", ["interviewer", "admin"])
def test_interview_under_other_event_of_same_study_answers_404(world, actor_label):
    study = world.studies["A"]
    path = _interview_path(study, event_index=1)
    assert_not_found(call(world.actors[actor_label], "get", path), "get")
    assert_not_found(
        call(world.actors[actor_label], "patch", path, body={"proband_has_taken_meds": True}),
        "patch",
    )


@pytest.mark.parametrize("actor_label", ["interviewer", "admin"])
def test_intake_list_of_interview_from_other_study_answers_404(world, actor_label):
    study = world.studies["A"]
    for interview_id in (world.studies["B"].interview_id, uuid.uuid4()):
        response = call(
            world.actors[actor_label],
            "get",
            f"api/study/{study.id}/interview/{interview_id}/intake",
        )
        assert_not_found(response, str(interview_id))


@pytest.mark.parametrize("actor_label", ["interviewer", "admin"])
def test_intake_of_other_study_or_other_interview_answers_404(world, actor_label):
    actor = world.actors[actor_label]
    study = _study("cross", 1)
    give_old_study_flags(world.actors["interviewer"], study.id, is_study_interviewer=True)
    owner = world.actors["interviewer"]
    first = _enter_interview(owner, study, unique_name("P"))["id"]
    second = _enter_interview(owner, study, unique_name("P"))["id"]
    first_intake = _add_intake(owner, study, first)["id"]
    second_intake = _add_intake(owner, study, second)["id"]
    other = world.studies["B"]
    cases = [
        _intake_path(study, interview_id=other.interview_id, intake_id=other.intake_id),
        _intake_path(study, interview_id=first, intake_id=other.intake_id),
        _intake_path(study, interview_id=first, intake_id=second_intake),
        _intake_path(study, interview_id=first, intake_id=uuid.uuid4()),
    ]
    for path in cases:
        assert_not_found(call(actor, "get", path), f"get {path}")
        assert_not_found(call(actor, "patch", path, body=intake_body()), f"patch {path}")
        assert_not_found(call(actor, "delete", path), f"delete {path}")
    response = call(
        actor,
        "post",
        f"api/study/{study.id}/interview/{other.interview_id}/intake",
        body=intake_body(),
    )
    assert_not_found(response, "post intake to interview of another study")
    for path in (
        _intake_path(other),
        _intake_path(study, interview_id=first, intake_id=first_intake),
        _intake_path(study, interview_id=second, intake_id=second_intake),
    ):
        assert_status(call(world.actors["admin"], "get", path), 200, path)
    other_intakes = req(f"api/study/{other.id}/interview/{other.interview_id}/intake")
    assert len(other_intakes) == 1


def test_intake_list_filter_with_interview_of_other_study_returns_nothing(world):
    study = world.studies["A"]
    other = world.studies["B"]
    for suffix in ("intake", "intake/details"):
        response = call(
            world.actors["interviewer"],
            "get",
            f"api/study/{study.id}/proband/{PROBAND}/{suffix}",
            query={"interview_id": str(other.interview_id)},
        )
        assert assert_status(response, 200, suffix)["items"] == []


def _fresh_study_with_interviewers(world):
    study = _study("delete", 1)
    for label in ("interviewer", "interviewer2"):
        give_old_study_flags(world.actors[label], study.id, is_study_interviewer=True)
    give_old_study_flags(world.actors["study_admin"], study.id, is_study_admin=True)
    return study


def test_interview_delete_refusals_explain_ownership_window_and_intakes(world):
    owner = world.actors["interviewer"]
    other = world.actors["interviewer2"]
    display_name = unique_name("Owner Name")
    req(f"api/user/{owner.user_id}", method="patch", b={"display_name": display_name})
    study = _fresh_study_with_interviewers(world)

    foreign = _enter_interview(owner, study, unique_name("P"))
    refusal = assert_refused(
        call(other, "delete", _interview_path(study, foreign["id"])), "ownership"
    )
    assert display_name in refusal["detail"]
    assert refusal["roles_providing_it"] == role_labels_providing(Capability.DATA_MANAGE)

    expired = _enter_interview(owner, study, unique_name("P"))
    pretend_interview_was_entered_hours_ago(expired["id"], WINDOW_HOURS + 1)
    refusal = assert_refused(
        call(owner, "delete", _interview_path(study, expired["id"])), "window_expired"
    )
    shown = req(_interview_path(study, expired["id"]))["self_delete_until_utc"]
    assert refusal["window_ends_at"][:19] == shown[:19]

    with_intakes = _enter_interview(owner, study, unique_name("P"))
    _add_intake(owner, study, with_intakes["id"])
    assert_refused(
        call(owner, "delete", _interview_path(study, with_intakes["id"])), "has_intakes", status=409
    )

    for interview in (foreign, expired, with_intakes):
        assert_status(
            call(world.actors["admin"], "get", _interview_path(study, interview["id"])), 200
        )


def test_interviewer_deletes_own_fresh_interview_without_intakes(world):
    study = _fresh_study_with_interviewers(world)
    interview = _enter_interview(world.actors["interviewer"], study, unique_name("P"))
    assert_status(
        call(world.actors["interviewer"], "delete", _interview_path(study, interview["id"])), 204
    )


# data.write is the least that deletes anything (own data), so refusals name it.
@pytest.mark.parametrize(
    "actor_label, expected",
    [
        ("viewer", "data.write"),
        ("exporter", "data.write"),
        ("exporter_all", "data.write"),
        ("user_manager", "data.write"),
        ("coordinator", "data.write"),
        ("nobody", 404),
    ],
)
def test_roles_without_data_write_can_not_delete_interviews_or_intakes(
    world, actor_label, expected
):
    study = world.studies["A"]
    unknown = uuid.uuid4()
    for path in (
        _interview_path(study),
        _intake_path(study),
        _interview_path(study, interview_id=unknown),
        _intake_path(study, intake_id=unknown),
    ):
        response = call(world.actors[actor_label], "delete", path)
        if expected == 404:
            assert_not_found(response, path)
        else:
            assert_refused(response, "missing_capability", expected, context=path)
    assert_status(call(world.actors["admin"], "get", _intake_path(study)), 200)


@pytest.mark.parametrize("actor_label", ["admin", "study_admin"])
def test_data_manage_deletes_any_interview_and_intake_regardless_of_owner_window_and_intakes(
    world, actor_label
):
    study = _fresh_study_with_interviewers(world)
    owner = world.actors["interviewer"]
    interview = _enter_interview(owner, study, unique_name("P"))
    first_intake = _add_intake(owner, study, interview["id"])["id"]
    _add_intake(owner, study, interview["id"])
    pretend_interview_was_entered_hours_ago(interview["id"], WINDOW_HOURS + 1)
    actor = world.actors[actor_label]
    path = _intake_path(study, interview_id=interview["id"], intake_id=first_intake)
    assert_status(call(actor, "delete", path), 200, "intake")
    assert_status(call(actor, "delete", _interview_path(study, interview["id"])), 204, "interview")
    assert_not_found(call(world.actors["admin"], "get", _interview_path(study, interview["id"])))
    assert (
        req(f"api/study/{study.id}/proband/{interview['proband_external_id']}/intake")["items"]
        == []
    )


def test_interviewer_deletes_intake_of_own_interview_without_time_window(world):
    study = _fresh_study_with_interviewers(world)
    owner = world.actors["interviewer"]
    interview = _enter_interview(owner, study, unique_name("P"))
    first = _add_intake(owner, study, interview["id"])["id"]
    second = _add_intake(owner, study, interview["id"])["id"]
    pretend_interview_was_entered_hours_ago(interview["id"], WINDOW_HOURS + 1)
    other_path = _intake_path(study, interview_id=interview["id"], intake_id=second)
    assert_refused(call(world.actors["interviewer2"], "delete", other_path), "ownership")
    own_path = _intake_path(study, interview_id=interview["id"], intake_id=first)
    assert_status(call(owner, "delete", own_path), 200)


def test_open_study_lets_every_user_record_data_including_user_manager_and_coordinator(world):
    study = world.studies["N"]
    req(f"api/study/{study.id}", method="patch", b={"no_permissions": True})
    try:
        entered = {}
        for label in ("nobody", "user_manager", "coordinator"):
            actor = world.actors[label]
            assert_status(call(actor, "get", f"api/study/{study.id}/interview"), 200, label)
            interview = _enter_interview(actor, study, unique_name("P"))
            assert interview["interviewer_user_id"] == str(actor.user_id)
            entered[label] = interview
        _add_intake(world.actors["nobody"], study, entered["nobody"]["id"])
        assert_refused(
            call(
                world.actors["coordinator"],
                "delete",
                _interview_path(study, entered["nobody"]["id"]),
            ),
            "ownership",
        )
        assert_status(
            call(
                world.actors["user_manager"],
                "delete",
                _interview_path(study, entered["user_manager"]["id"]),
            ),
            204,
        )
    finally:
        req(f"api/study/{study.id}", method="patch", b={"no_permissions": False})


def test_study_permission_row_without_any_flag_gives_no_access_to_interviews(world):
    study = world.studies["A"]
    actor = create_actor("no-flags")
    give_old_study_flags(
        actor, study.id, is_study_viewer=False, is_study_interviewer=False, is_study_admin=False
    )
    assert_not_found(call(actor, "get", f"api/study/{study.id}/interview"))
