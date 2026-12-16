"""Audit events of study settings and own tokens, and who reads the audit log, filtered and as CSV.

Live server. Studies and accounts whose events a test counts are created by that test, so
events of other tests never match its filters. Export audit events are tested with the export
jobs in `tests_access_routes_export.py`.
"""

import csv
import datetime
import io
import json
import uuid
from dataclasses import dataclass

import pytest
import requests

from access_test_helpers import (
    PASSWORD,
    Actor,
    admin_actor,
    assert_not_found,
    assert_refused,
    assert_status,
    call,
    create_actor,
    grant_role_directly,
    list_audit_events,
    unique_name,
)
from utils import authorize_for_session, create_test_study, get_medlogserver_base_url, req

AUDIT_CSV_HEADER = [
    "id",
    "at",
    "actor_user_id",
    "actor_token_id",
    "actor_kind",
    "action",
    "target_user_id",
    "study_id",
    "role",
    "scope",
    "source",
    "reason",
    "details",
]


@dataclass
class World:
    study_a: uuid.UUID
    study_b: uuid.UUID
    study_c: uuid.UUID
    actors: dict[str, Actor]


def _new_study(label: str) -> uuid.UUID:
    return create_test_study(study_name=unique_name(label)).study.id


@pytest.fixture(scope="module")
def world():
    study_a, study_b, study_c = _new_study("Audit A"), _new_study("Audit B"), _new_study("Audit C")
    actors = {"admin": admin_actor()}
    for label in (
        "study_admin",
        "coordinator",
        "interviewer",
        "exporter",
        "viewer",
        "exporter_all",
        "user_manager",
        "user_manager_legacy",
        "nobody",
    ):
        actors[label] = create_actor(label)
    grant_role_directly(actors["study_admin"], "study_admin", study_id=study_a)
    grant_role_directly(actors["study_admin"], "viewer", study_id=study_b)
    grant_role_directly(actors["coordinator"], "study_coordinator", scope="instance")
    grant_role_directly(actors["interviewer"], "interviewer", study_id=study_a)
    grant_role_directly(actors["exporter"], "exporter", study_id=study_a)
    grant_role_directly(actors["viewer"], "viewer", study_id=study_a)
    grant_role_directly(actors["exporter_all"], "exporter", scope="all_studies")
    grant_role_directly(actors["user_manager"], "user_manager", scope="instance")
    grant_role_directly(
        actors["user_manager_legacy"], "user_manager", scope="instance", source="legacy"
    )
    # One event on A and one on B, so that a study filter has something to show.
    for study_id in (study_a, study_b):
        assert_status(
            call(
                actors["admin"],
                "post",
                "api/access/grants",
                body={
                    "user_id": str(actors["nobody"].user_id),
                    "role": "viewer",
                    "scope": "study",
                    "study_id": str(study_id),
                },
            ),
            201,
        )
        _revoke_all_grants_on(actors["admin"], actors["nobody"], study_id)
    yield World(study_a, study_b, study_c, actors)


def _revoke_all_grants_on(admin: Actor, holder: Actor, study_id: uuid.UUID) -> None:
    grants = assert_status(
        call(
            admin,
            "get",
            "api/access/grants",
            query={"user_id": str(holder.user_id), "study_id": str(study_id)},
        ),
        200,
    )["items"]
    for grant in grants:
        assert_status(call(admin, "delete", f"api/access/grants/{grant['id']}"), 204)


def _audit(actor: Actor, **query) -> requests.Response:
    return call(actor, "get", "api/access/audit", query=query)


def _is_study_setting_event(event: dict) -> bool:
    # Every study of these tests also has its `study_created` event, tested on its own.
    return event["action"].startswith("study_") and event["action"] != "study_created"


def _event_actions(study_id: uuid.UUID) -> list[tuple[str, dict]]:
    return [
        (event["action"], event["details"])
        for event in list_audit_events(study_id=study_id)
        if _is_study_setting_event(event)
    ]


# ── audit events of study settings ────────────────────────────────────────────


def test_study_setting_changes_write_one_audit_event_per_real_change(
    world, close_opened_studies_afterwards
):
    study_admin = create_actor("settings-study-admin")
    study_id = _new_study("Einstellungen")
    grant_role_directly(study_admin, "study_admin", study_id=study_id)
    close_opened_studies_afterwards.append(study_id)
    path = f"api/study/{study_id}"

    for body in (
        {"no_permissions": True},
        {"no_permissions": True, "display_name": unique_name("Umbenannt")},
        {"no_permissions": False},
        {"deactivated": True},
        {"deactivated": True},
        {"deactivated": False},
    ):
        assert_status(call(study_admin, "patch", path, body=body), 200, str(body))

    actions = _event_actions(study_id)
    assert [action for action, _ in actions] == [
        "study_open_access_changed",
        "study_open_access_changed",
        "study_deactivated",
        "study_reactivated",
    ]
    assert [details.get("no_permissions") for _, details in actions[:2]] == [True, False]
    for event in list_audit_events(study_id=study_id):
        if _is_study_setting_event(event):
            assert event["actor_user_id"] == study_admin.user_id
            assert event["actor_kind"] == "user"


def test_one_patch_changing_two_settings_writes_both_events(world, close_opened_studies_afterwards):
    study_id = _new_study("Beides")
    close_opened_studies_afterwards.append(study_id)
    body = {"no_permissions": True, "deactivated": True}
    assert_status(call(world.actors["admin"], "patch", f"api/study/{study_id}", body=body), 200)
    assert sorted(action for action, _ in _event_actions(study_id)) == [
        "study_deactivated",
        "study_open_access_changed",
    ]


def test_refused_study_setting_changes_write_no_event(world):
    study_id = _new_study("Verweigert")
    coordinator = world.actors["coordinator"]
    interviewer = create_actor("settings-interviewer")
    grant_role_directly(interviewer, "interviewer", study_id=study_id)
    assert_refused(
        call(coordinator, "patch", f"api/study/{study_id}", body={"no_permissions": True}),
        "missing_capability",
        missing_capability="study.open_access",
    )
    assert_refused(
        call(interviewer, "patch", f"api/study/{study_id}", body={"deactivated": True}),
        "missing_capability",
        missing_capability="study.configure",
    )
    assert _event_actions(study_id) == []
    response = call(coordinator, "patch", f"api/study/{study_id}", body={"deactivated": True})
    assert_status(response, 200)
    assert [action for action, _ in _event_actions(study_id)] == ["study_deactivated"]


# ── audit events of own API tokens ────────────────────────────────────────────


def test_own_api_token_creation_and_revocation_write_audit_events(world):
    owner = create_actor("token-owner")
    session = authorize_for_session(owner.user_name, PASSWORD)
    created = req("api/user/me/api-token", "post", b={"name": "Skript"}, session=session)
    (created_event,) = list_audit_events(target_user_id=owner.user_id, action="token_created")
    assert created_event["actor_user_id"] == owner.user_id
    assert created_event["details"]["token_id"] == created["id"]
    assert created_event["details"]["name"] == "Skript"
    assert created["token"] not in json.dumps(created_event, default=str)

    req(
        f"api/user/me/api-token/{created['id']}",
        "delete",
        session=session,
        expected_http_code=204,
    )
    (revoked_event,) = list_audit_events(target_user_id=owner.user_id, action="token_revoked")
    assert revoked_event["actor_user_id"] == owner.user_id
    assert revoked_event["details"]["token_id"] == created["id"]

    req(
        f"api/user/me/api-token/{uuid.uuid4()}",
        "delete",
        session=session,
        expected_http_code=404,
    )
    assert len(list_audit_events(target_user_id=owner.user_id, action="token_revoked")) == 1


# ── reading the audit log ─────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def audited_history(world):
    """Events on two fresh studies and one fresh account X."""
    admin = world.actors["admin"]
    study_1, study_2 = _new_study("Verlauf 1"), _new_study("Verlauf 2")
    user_name = unique_name("verlauf-x")
    created = assert_status(
        call(
            world.actors["user_manager"],
            "post",
            "api/user",
            body={"user_name": user_name, "password": PASSWORD},
        ),
        200,
    )
    user_x = uuid.UUID(created["id"])
    session = authorize_for_session(user_name, PASSWORD)
    req("api/user/me/api-token", "post", b={"name": "x"}, session=session)
    assert_status(call(admin, "post", f"api/study/{study_1}/export", query={"format": "csv"}), 200)
    assert_status(call(admin, "patch", f"api/study/{study_2}", body={"deactivated": True}), 200)
    (export_event,) = list_audit_events(study_id=study_1, action="export_created")
    return {"study_1": study_1, "study_2": study_2, "user_x": user_x, "export": export_event}


def _items(response: requests.Response) -> list[dict]:
    return assert_status(response, 200)["items"]


@pytest.mark.parametrize("reader", ["admin", "user_manager", "user_manager_legacy"])
def test_audit_log_filters_by_study_user_action_and_time(world, audited_history, reader):
    actor = world.actors[reader]
    study_1, user_x = audited_history["study_1"], audited_history["user_x"]
    export_event = audited_history["export"]

    newest = _items(_audit(actor, limit=50))
    times = [event["at"] for event in newest]
    assert times == sorted(times, reverse=True), "newest first"

    on_study_1 = _items(_audit(actor, study_id=str(study_1)))
    assert on_study_1 and all(event["study_id"] == str(study_1) for event in on_study_1)
    assert str(export_event["id"]) in {event["id"] for event in on_study_1}

    of_x = _items(_audit(actor, user_id=str(user_x), limit=1000))
    assert {event["action"] for event in of_x} == {"user_created", "token_created"}
    assert all(str(user_x) in (event["actor_user_id"], event["target_user_id"]) for event in of_x)

    exports = _items(_audit(actor, action="export_created", limit=1000))
    assert {event["action"] for event in exports} == {"export_created"}

    since = _items(_audit(actor, since=export_event["at"].isoformat(), limit=1000))
    assert str(export_event["id"]) in {event["id"] for event in since}
    assert all(event["at"] >= export_event["at"].isoformat() for event in since)

    combined = _items(_audit(actor, study_id=str(study_1), action="export_created"))
    assert [event["id"] for event in combined] == [str(export_event["id"])]

    first_page = assert_status(_audit(actor, user_id=str(user_x), limit=1, offset=0), 200)
    second_page = assert_status(_audit(actor, user_id=str(user_x), limit=1, offset=1), 200)
    assert first_page["total_count"] == second_page["total_count"] == 2
    assert first_page["items"][0]["id"] != second_page["items"][0]["id"]

    for malformed in ({"since": "gestern"}, {"study_id": "abc"}, {"action": "Grant Created"}):
        assert_status(_audit(actor, **malformed), 422, str(malformed))


@pytest.mark.parametrize("csv_format", [False, True])
@pytest.mark.parametrize(
    "actor_label, expected",
    [
        ("study_admin", {"none": 403, "A": 200, "B": 403, "C": 404, "random": 404}),
        ("coordinator", {"none": 403, "A": 200, "B": 200}),
        ("interviewer", {"none": 403, "A": 403}),
        ("exporter", {"none": 403, "A": 403}),
        ("viewer", {"none": 403, "A": 403}),
        ("exporter_all", {"none": 403, "A": 403}),
        ("nobody", {"none": 403, "A": 404}),
    ],
)
def test_audit_log_access_follows_audit_read_or_access_manage_on_the_filtered_study(
    world, actor_label, expected, csv_format
):
    study_ids = {
        "A": world.study_a,
        "B": world.study_b,
        "C": world.study_c,
        "random": uuid.uuid4(),
    }
    actor = world.actors[actor_label]
    for case, status in expected.items():
        query = {} if case == "none" else {"study_id": str(study_ids[case])}
        if csv_format:
            query["format"] = "csv"
        response = _audit(actor, **query)
        context = f"{actor_label} {case} csv={csv_format}"
        if status == 404:
            assert_not_found(response, context)
        elif status == 403:
            missing = "audit.read" if case == "none" else "access.manage"
            assert_refused(
                response, "missing_capability", missing_capability=missing, context=context
            )
        else:
            assert_status(response, 200, context)
            if not csv_format:
                study_ids_listed = {event["study_id"] for event in response.json()["items"]}
                assert study_ids_listed == {str(study_ids[case])}, context


def _csv_rows(response: requests.Response) -> list[dict]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    assert ".csv" in response.headers["content-disposition"]
    reader = csv.reader(io.StringIO(response.text))
    header = next(reader)
    assert header == AUDIT_CSV_HEADER
    return [dict(zip(header, row)) for row in reader]


def test_audit_log_downloads_as_csv(world):
    admin, study_admin = world.actors["admin"], world.actors["study_admin"]
    study_a = str(world.study_a)
    listed = assert_status(_audit(admin, study_id=study_a, limit=1), 200)
    rows = _csv_rows(_audit(admin, study_id=study_a, format="csv", limit=1))
    assert len(rows) == listed["total_count"], "the CSV ignores limit and offset"
    everything = _items(_audit(admin, study_id=study_a, limit=1000))
    assert [row["id"] for row in rows] == [event["id"] for event in everything]
    for row in rows:
        assert row["study_id"] == study_a
        if row["details"]:
            json.loads(row["details"])

    rows_of_study_admin = _csv_rows(_audit(study_admin, study_id=study_a, format="csv"))
    assert [row["id"] for row in rows_of_study_admin] == [row["id"] for row in rows]


def test_audit_log_is_never_answered_with_401_for_a_logged_in_reader(world):
    for actor in world.actors.values():
        assert _audit(actor).status_code != 401
    response = requests.get(
        f"{get_medlogserver_base_url()}/api/access/audit",
        timeout=30,
        params={"since": datetime.datetime(2026, 1, 1).isoformat()},
    )
    assert response.status_code == 401
