"""Who may create, list, read and download the exports of a study.

Live server. Built once per module:

* A, B: one interview each. D: an export created before deactivation. N: open study.
* One export job per study A, B and D, created by admin; A and D are waited for together.
* Actors: admin, study admin of A and D, interviewer of A and D, viewer of A, two exporters of
  A, exporter of D, exporter of all studies, user manager, study coordinator, a user without
  any grant.
"""

import datetime
import time
import uuid
from dataclasses import dataclass

import pytest

from access_test_helpers import (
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
    utc_now,
)
from utils import create_test_study, req

# The ad-hoc job runner skips a tick while the previous one still runs earlier jobs, so a new
# job is taken within two ticks; the margin covers the request round trips.
PICKUP_TICKS = 2
PICKUP_MARGIN_SECONDS = 5
# Once the worker has taken the jobs, a study with one interview exports in a few seconds.
EXPORT_WAIT_SECONDS = 60


@dataclass
class StudyWithExport:
    id: uuid.UUID
    name: str
    key: str
    job_id: str | None = None


@dataclass
class World:
    studies: dict[str, StudyWithExport]
    actors: dict[str, Actor]


def _study(label: str, with_interview: bool = True) -> StudyWithExport:
    name = unique_name(f"Access Export {label}")
    data = create_test_study(
        study_name=name,
        with_events=1 if with_interview else 0,
        with_interviews_per_event_per_proband=1 if with_interview else 0,
        proband_count=1,
    )
    return StudyWithExport(id=data.study.id, name=name, key=data.study.key)


def _create_export(actor: Actor, study: StudyWithExport) -> str:
    response = call(actor, "post", f"api/study/{study.id}/export", query={"format": "csv"})
    return assert_status(response, 200, f"{actor.label} creates export")["export_id"]


def _ad_hoc_runner_interval_seconds() -> float:
    """The worker only looks for queued jobs once per tick of this interval job."""
    runners = req("api/debug/worker/job", q={"filter_task": "RUN_ADHOC_JOBS"})
    assert len(runners) == 1, f"precondition: expected one RUN_ADHOC_JOBS job, got {runners}"
    (runner,) = runners
    return datetime.timedelta(**runner["interval_params"]).total_seconds()


def _job_state(study: StudyWithExport, job_id: str) -> str:
    job = req(f"api/study/{study.id}/export/{job_id}")
    assert job["state"] != "failed", f"export of {study.name} failed: {job}"
    return job["state"]


def _describe_running_ad_hoc_jobs() -> str:
    """The runner takes no new job while an earlier one still runs, so a slow job of another
    test looks like an export task the worker ignores. Naming it points at the real cause."""
    running = [
        job
        for job in req("api/debug/worker/job", q={"filter_job_state": "running"})
        if not job["interval_params"]
    ]
    if not running:
        return "No ad-hoc job is running at the moment."
    described = ", ".join(
        f"{job['task_name']} {job['id']} (started {job['run_started_at']})" for job in running
    )
    return f"Ad-hoc jobs running at the moment, which may hold up the runner: {described}."


def _assert_worker_takes_the_jobs(study_and_job: list[tuple[StudyWithExport, str]]) -> None:
    """Precondition: within two runner ticks, the worker has started on at least one job.

    The conftest monitor only notices a dead worker. A live worker that ignores export jobs
    (for example after a change to the task registry) would otherwise only show up as an
    export that never finishes.
    """
    pickup_seconds = PICKUP_TICKS * _ad_hoc_runner_interval_seconds() + PICKUP_MARGIN_SECONDS
    deadline = time.monotonic() + pickup_seconds
    while all(_job_state(study, job_id) == "queued" for study, job_id in study_and_job):
        assert time.monotonic() < deadline, (
            f"precondition: the worker took none of the export jobs within {PICKUP_TICKS} ticks "
            f"of the ad-hoc job runner ({pickup_seconds:.0f} s). It is running but does not "
            f"pick up export jobs: check the export task registration and the RUN_ADHOC_JOBS job. "
            f"{_describe_running_ad_hoc_jobs()}"
        )
        time.sleep(0.5)


def _wait_until_finished(study_and_job: list[tuple[StudyWithExport, str]]) -> None:
    """Stops as soon as every job succeeded, fails at once on a failed job."""
    _assert_worker_takes_the_jobs(study_and_job)
    pending = list(study_and_job)
    deadline = time.monotonic() + EXPORT_WAIT_SECONDS
    while pending:
        study, job_id = pending[0]
        state = _job_state(study, job_id)
        if state == "success":
            pending.pop(0)
            continue
        assert time.monotonic() < deadline, (
            f"the worker took the export jobs, but the export of {study.name} is still "
            f"{state} after {EXPORT_WAIT_SECONDS} s"
        )
        time.sleep(0.5)


def _export_paths(study: StudyWithExport, job_id: str | None = None) -> dict[str, tuple[str, str]]:
    job_id = job_id or study.job_id
    base = f"api/study/{study.id}/export"
    return {
        "list": ("get", base),
        "create": ("post", base),
        "get": ("get", f"{base}/{job_id}"),
        "download": ("get", f"{base}/{job_id}/download"),
    }


@pytest.fixture(scope="module")
def world():
    studies = {
        "A": _study("A"),
        "B": _study("B"),
        "D": _study("D"),
        "N": _study("N", with_interview=False),
    }
    actors = {"admin": admin_actor()}
    for label in (
        "study_admin",
        "interviewer",
        "viewer",
        "exporter",
        "exporter2",
        "exporter_of_d",
        "exporter_all",
        "user_manager",
        "coordinator",
        "nobody",
    ):
        actors[label] = create_actor(label)
    for study in ("A", "D"):
        grant_role_directly(actors["study_admin"], "study_admin", study_id=studies[study].id)
        grant_role_directly(actors["interviewer"], "interviewer", study_id=studies[study].id)
    grant_role_directly(actors["viewer"], "viewer", study_id=studies["A"].id)
    grant_role_directly(actors["user_manager"], "user_manager", scope="instance")
    grant_role_directly(actors["exporter"], "exporter", study_id=studies["A"].id)
    grant_role_directly(actors["exporter2"], "exporter", study_id=studies["A"].id)
    grant_role_directly(actors["exporter_of_d"], "exporter", study_id=studies["D"].id)
    grant_role_directly(actors["exporter_all"], "exporter", scope="all_studies")
    grant_role_directly(actors["coordinator"], "study_coordinator", scope="instance")
    for label in ("A", "B", "D"):
        studies[label].job_id = _create_export(actors["admin"], studies[label])
    _wait_until_finished([(studies["A"], studies["A"].job_id), (studies["D"], studies["D"].job_id)])
    req(f"api/study/{studies['D'].id}", method="patch", b={"deactivated": True})
    req(f"api/study/{studies['N'].id}", method="patch", b={"no_permissions": True})
    yield World(studies=studies, actors=actors)
    req(f"api/study/{studies['N'].id}", method="patch", b={"no_permissions": False})


@pytest.mark.parametrize(
    "actor_label, expected",
    [
        ("admin", 200),
        ("study_admin", 200),
        ("exporter", 200),
        ("exporter_all", 200),
        ("user_manager", 403),
        ("coordinator", 403),
        ("interviewer", 403),
        ("viewer", 403),
        ("nobody", 404),
    ],
)
def test_export_routes_follow_the_export_capability_of_the_study(world, actor_label, expected):
    study = world.studies["A"]
    actor = world.actors[actor_label]
    for route, (method, path) in _export_paths(study).items():
        response = call(actor, method, path)
        context = f"{actor_label} {route}"
        if expected == 200:
            assert_status(response, 200, context)
        elif expected == 404:
            assert_not_found(response, context)
        else:
            assert_refused(
                response, "missing_capability", "export.run", study.name, context=context
            )
    if expected == 200:
        download = call(actor, "get", _export_paths(study)["download"][1])
        assert download.headers["content-type"].startswith("text/csv")
        assert download.content


@pytest.mark.parametrize("actor_label", ["admin", "exporter", "exporter_all"])
def test_export_job_is_only_reachable_through_its_own_study(world, actor_label):
    study = world.studies["A"]
    foreign_job = world.studies["B"].job_id
    for route in ("get", "download"):
        method, path = _export_paths(study, foreign_job)[route]
        response = call(world.actors[actor_label], method, path)
        assert_not_found(response, f"{actor_label} {route}")
        assert response.json()["detail"] == (
            f"Ein Exportauftrag mit der ID '{foreign_job}' gibt es in dieser Studie nicht."
        )


def test_open_study_does_not_open_export_jobs_of_other_studies(world):
    open_study = world.studies["N"]
    for route in ("get", "download"):
        method, path = _export_paths(open_study, world.studies["A"].job_id)[route]
        assert_not_found(call(world.actors["nobody"], method, path), route)


@pytest.mark.parametrize("actor_label", ["admin", "exporter"])
def test_export_routes_answer_404_for_worker_jobs_that_are_no_export(world, actor_label):
    other_jobs = [
        job for job in req("api/debug/worker/job") if "export" not in (job.get("tags") or [])
    ]
    assert other_jobs, "precondition: the worker has no job besides exports to test with"
    study = world.studies["A"]
    for job_id in (other_jobs[0]["id"], str(uuid.uuid4())):
        for route in ("get", "download"):
            method, path = _export_paths(study, job_id)[route]
            assert_not_found(call(world.actors[actor_label], method, path), f"{route} {job_id}")


def test_export_jobs_are_shared_among_exporters_of_the_study(world):
    study = world.studies["A"]
    own_job = _create_export(world.actors["exporter"], study)
    for label in ("exporter2", "study_admin"):
        listed = assert_status(
            call(world.actors[label], "get", f"api/study/{study.id}/export", query={"limit": 1000}),
            200,
            label,
        )
        listed_ids = {job["export_id"] for job in listed["items"]}
        assert {own_job, study.job_id} <= listed_ids, label
        assert world.studies["B"].job_id not in listed_ids, label
        assert_status(
            call(world.actors[label], "get", f"api/study/{study.id}/export/{own_job}"), 200
        )


@pytest.mark.parametrize(
    "actor_label, expected",
    [("admin", 200), ("exporter_of_d", 200), ("interviewer", 403), ("nobody", 404)],
)
def test_export_stays_allowed_on_deactivated_study(world, actor_label, expected):
    study = world.studies["D"]
    for route, (method, path) in _export_paths(study).items():
        response = call(world.actors[actor_label], method, path)
        context = f"{actor_label} {route}"
        if expected == 200:
            assert_status(response, 200, context)
        elif expected == 404:
            assert_not_found(response, context)
        else:
            refusal = assert_refused(response, "missing_capability", "export.run", context=context)
            assert "study_deactivated" not in refusal or not refusal["study_deactivated"], refusal


def test_export_on_open_study_is_allowed_for_every_logged_in_user(world):
    study = world.studies["N"]
    created = {}
    for label in ("nobody", "user_manager", "coordinator", "interviewer"):
        actor = world.actors[label]
        created[label] = _create_export(actor, study)
        assert_status(call(actor, "get", f"api/study/{study.id}/export/{created[label]}"), 200)
    listed = assert_status(
        call(world.actors["nobody"], "get", f"api/study/{study.id}/export", query={"limit": 1000}),
        200,
    )
    assert set(created.values()) <= {job["export_id"] for job in listed["items"]}


def test_caller_without_export_run_learns_nothing_about_export_jobs(world):
    study = world.studies["A"]
    for route in ("get", "download"):
        existing = call(world.actors["interviewer"], *_export_paths(study)[route])
        unknown = call(world.actors["interviewer"], *_export_paths(study, str(uuid.uuid4()))[route])
        assert_refused(existing, "missing_capability", "export.run", context=route)
        assert existing.json() == unknown.json(), route

        hidden = call(world.actors["nobody"], *_export_paths(study)[route])
        hidden_unknown = call(
            world.actors["nobody"], *_export_paths(study, str(uuid.uuid4()))[route]
        )
        assert_not_found(hidden, route)
        assert_not_found(hidden_unknown, route)
        expected = f"Eine Studie mit der ID {study.id} gibt es nicht."
        assert hidden.json()["detail"] == hidden_unknown.json()["detail"] == expected


def _events_since(started, study_id: uuid.UUID, action: str) -> list[dict]:
    return [
        event
        for event in list_audit_events(study_id=study_id, action=action)
        if event["at"] >= started
    ]


def test_export_creation_and_every_download_write_audit_entries(world):
    started = utc_now()
    study_a, study_b, study_d = (world.studies[label] for label in ("A", "B", "D"))
    exporter, exporter2 = world.actors["exporter"], world.actors["exporter2"]

    job_id = _create_export(exporter, study_a)
    (created,) = _events_since(started, study_a.id, "export_created")
    assert created["actor_user_id"] == exporter.user_id
    assert created["details"] == {
        "export_job_id": job_id,
        "format": "csv",
        "study_key": study_a.key,
    }

    download_a = _export_paths(study_a)["download"][1]
    for actor in (exporter, exporter, exporter2):
        assert_status(call(actor, "get", download_a), 200, actor.label)
    download_d = _export_paths(study_d)["download"][1]
    assert_status(call(world.actors["exporter_of_d"], "get", download_d), 200)

    assert_refused(
        call(world.actors["viewer"], "get", download_a),
        "missing_capability",
        missing_capability="export.run",
    )
    assert_not_found(call(exporter, "get", _export_paths(study_a, study_b.job_id)["download"][1]))
    assert_not_found(call(world.actors["nobody"], "get", download_a))

    downloads_a = _events_since(started, study_a.id, "export_downloaded")
    assert sorted(event["actor_user_id"] for event in downloads_a) == sorted(
        [exporter.user_id, exporter.user_id, exporter2.user_id]
    )
    assert {event["details"]["export_job_id"] for event in downloads_a} == {study_a.job_id}
    (download_of_d,) = _events_since(started, study_d.id, "export_downloaded")
    assert download_of_d["actor_user_id"] == world.actors["exporter_of_d"].user_id
