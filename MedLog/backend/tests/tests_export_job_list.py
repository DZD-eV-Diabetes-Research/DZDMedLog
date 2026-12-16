"""The export list of a study shows the export jobs of that study, page by page.

In-process on a throwaway database. See `access_instance.py`.
"""

import datetime

import pytest

from access_instance import Instance, utc_now
from isolated_db import isolated_database, isolated_db  # noqa: F401

pytestmark = pytest.mark.no_live_server


@pytest.fixture
def sqlite_database(request, tmp_path, monkeypatch):
    """One SQLite variant: the list does not depend on the database."""
    with isolated_database("sqlite_fk_on", request, tmp_path, monkeypatch) as sqlite_database:
        yield sqlite_database


def _add_export_job(instance: Instance, study_id, created_at, last_error=None):
    from medlogserver.worker.tasks import Tasks

    return instance.add_worker_job(
        task_name=Tasks.EXPORT_STUDY_INTAKES.name,
        task_params={"study_id": str(study_id), "format_": "csv"},
        tags=["export", str(study_id)],
        created_at=created_at,
        last_error=last_error,
    )


def _instance_with_older_jobs_of_other_studies(monkeypatch):
    """Older jobs of another study and a drug import come first in the default order
    (created_at ascending), more of them than fit on one page."""
    from medlogserver.worker.tasks import Tasks

    instance = Instance(monkeypatch)
    start = utc_now() - datetime.timedelta(days=1)
    other_study_id = instance.add_study("Other study")
    for minute in range(5):
        _add_export_job(instance, other_study_id, start + datetime.timedelta(minutes=minute))
    instance.add_worker_job(
        task_name=Tasks.DRUG_DATA_LOAD.name,
        task_params={},
        tags=[],
        created_at=start + datetime.timedelta(minutes=5),
    )
    study_id = instance.add_study("Exported study")
    instance.add_user("exporter")
    instance.grant("exporter", "exporter", scope="study")
    job_ids = [
        _add_export_job(instance, study_id, start + datetime.timedelta(minutes=10)),
        _add_export_job(instance, study_id, start + datetime.timedelta(minutes=11)),
        _add_export_job(
            instance, study_id, start + datetime.timedelta(minutes=12), last_error="kaputt"
        ),
    ]
    return instance, study_id, job_ids


def test_export_list_pages_through_the_exports_of_the_study_only(sqlite_database, monkeypatch):
    instance, study_id, job_ids = _instance_with_older_jobs_of_other_studies(monkeypatch)
    client = instance.as_user("exporter")

    first_page = client.get(f"/api/study/{study_id}/export", params={"limit": 2})
    second_page = client.get(
        f"/api/study/{study_id}/export", params={"limit": 2, "offset": 2}
    )

    assert first_page.status_code == 200, first_page.text
    assert second_page.status_code == 200, second_page.text
    assert first_page.json()["total_count"] == 3
    assert second_page.json()["total_count"] == 3
    listed_ids = [item["export_id"] for item in first_page.json()["items"]] + [
        item["export_id"] for item in second_page.json()["items"]
    ]
    assert listed_ids == [str(job_id) for job_id in job_ids]


def test_export_list_filtered_by_state_counts_only_matching_exports_of_the_study(
    sqlite_database, monkeypatch
):
    instance, study_id, job_ids = _instance_with_older_jobs_of_other_studies(monkeypatch)
    client = instance.as_user("exporter")

    failed = client.get(
        f"/api/study/{study_id}/export", params={"filter_job_state": "failed", "limit": 1}
    )
    queued = client.get(
        f"/api/study/{study_id}/export", params={"filter_job_state": "queued", "limit": 1}
    )

    assert failed.status_code == 200, failed.text
    assert failed.json()["total_count"] == 1
    assert [item["export_id"] for item in failed.json()["items"]] == [str(job_ids[2])]
    assert queued.json()["total_count"] == 2
    assert [item["export_id"] for item in queued.json()["items"]] == [str(job_ids[0])]
