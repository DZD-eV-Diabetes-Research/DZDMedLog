"""Tests for `update_running` in the drug data update status (issue #411).

The production finding: the footer showed a running drug data update for hours
although nothing ran. The web server queued a drug data load job at every start
(an empty DRUG_TABLE_PROVISIONING_SOURCE_DIR counted as a directory to load), the
job runner held that job back until DRUG_DATA_IMPORT_ALLOWED_HOURS, and with no
remote update available the status counted every queued load job as a running
update.

`update_running` is now true only while an update is in progress: a download job
runs or is queued, a dataset version is being imported, or a load job runs or is
about to run and there is a queued version for it to import.

All tests use the isolated database (SQLite, and PostgreSQL on `--db=postgres`).
"""

from typing import List, Optional
import asyncio
import datetime
import uuid

import pytest

from medlogserver.model.__tables__ import all_tables  # noqa: F401  (registers metadata)
from medlogserver.config import Config
from medlogserver.db.drug_data.importers import DRUG_IMPORTERS
from medlogserver.db.drug_data.drug_update_handler import drug_updater_handler
from medlogserver.model.drug_data import DrugDataSetVersion
from medlogserver.model.worker_job import WorkerJob, WorkerJobCreate, WorkerJobState
from medlogserver.worker.tasks import Tasks
from medlogserver.worker.tasks import run_ad_hoc_jobs

# the shared throwaway database fixture
from isolated_db import isolated_db  # noqa: F401

config = Config()
IMPORTER_CLASS = DRUG_IMPORTERS[config.DRUG_IMPORTER_PLUGIN]
SOURCE_NAME = IMPORTER_CLASS().dataset_name

# the versions of the production finding
ACTIVE = "20261201"
NEXT = "20270101"
OLDER = "20250101"


#####
# Helpers
#####


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _hours_without_now() -> List[int]:
    """Four allowed hours that do not contain the current hour (UTC)."""
    start = (_now().hour + 6) % 24
    return [(start + offset) % 24 for offset in range(4)]


def _version(version: str, import_status: str, current_active=None) -> DrugDataSetVersion:
    return DrugDataSetVersion(
        id=uuid.uuid4(),
        dataset_version=version,
        dataset_source_name=SOURCE_NAME,
        dataset_link=None,
        is_custom_drugs_collection=False,
        current_active=current_active,
        import_status=import_status,
        import_start_datetime_utc=_now() if import_status != "queued" else None,
        import_end_datetime_utc=_now() if import_status == "done" else None,
        import_path=f"/data/tmp/drugdata/{version}",
    )


async def _add(*rows):
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        session.add_all(rows)
        await session.commit()


async def _add_job(
    task: Tasks,
    state: WorkerJobState,
    tags: List[str],
    task_params: Optional[dict] = None,
    user_id: Optional[uuid.UUID] = None,
) -> WorkerJob:
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.worker_job import WorkerJobCRUD

    async with get_async_session_context() as session:
        async with WorkerJobCRUD.crud_context(session) as crud:
            job = await crud.create(
                WorkerJobCreate(
                    task_name=task.name,
                    task_params=task_params,
                    tags=tags,
                    user_id=user_id,
                )
            )
            if state == WorkerJobState.RUNNING:
                job.run_started_at = _now()
                session.add(job)
                await session.commit()
                await session.refresh(job)
            assert job.get_state() == state
            return job


async def _add_init_job() -> WorkerJob:
    """The job the web server queued at every start in production."""
    return await _add_job(
        Tasks.DRUG_DATA_LOAD,
        WorkerJobState.QUEUED,
        tags=["init-job", "drug-loading"],
        task_params={"source_dir": ""},
    )


async def _add_user(user_id: uuid.UUID):
    from medlogserver.model.user import User

    await _add(User(id=user_id, user_name=f"issue411-status-{user_id.hex[:8]}"))


async def _jobs(task: Optional[Tasks] = None) -> List[WorkerJob]:
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.worker_job import WorkerJobCRUD

    async with get_async_session_context() as session:
        async with WorkerJobCRUD.crud_context(session) as crud:
            return await crud.list(filter_task=task)


async def _status():
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD
    from medlogserver.db.worker_job import WorkerJobCRUD

    async with get_async_session_context() as session:
        async with (
            DrugDataSetVersionCRUD.crud_context(session) as version_crud,
            WorkerJobCRUD.crud_context(session) as job_crud,
        ):
            return await drug_updater_handler.DrugUpdateHandler().get_drug_update_status(
                version_crud, job_crud
            )


def _patch_remote_latest(monkeypatch, version: Optional[str]):
    """Let every importer instance see `version` as the newest remote release."""

    async def remote_latest(self):
        return version

    monkeypatch.setattr(
        IMPORTER_CLASS, "_check_for_remote_latest_dataset_version_cached", remote_latest
    )


def _set_allowed_hours(monkeypatch, hours: Optional[List[int]]):
    # the status and the job runner each read their own config instance
    monkeypatch.setattr(drug_updater_handler.config, "DRUG_DATA_IMPORT_ALLOWED_HOURS", hours)
    monkeypatch.setattr(run_ad_hoc_jobs.config, "DRUG_DATA_IMPORT_ALLOWED_HOURS", hours)


@pytest.fixture
def no_remote_update(monkeypatch):
    _patch_remote_latest(monkeypatch, None)


#####
# The production state
#####


def test_deferred_init_load_job_is_no_running_update(isolated_db, monkeypatch, no_remote_update):
    """Active version done, nothing queued, the init job waits for the allowed hours."""
    _set_allowed_hours(monkeypatch, _hours_without_now())

    async def scenario():
        await _add(_version(ACTIVE, "done", current_active=True))
        init_job = await _add_init_job()
        # the job runner really holds it back
        assert run_ad_hoc_jobs.drug_data_load_must_wait(
            init_job, run_ad_hoc_jobs.config, _now(), has_active_dataset=True
        )

        status = await _status()
        assert status.update_running is False
        assert status.update_running_version is None
        assert status.update_available is False
        assert status.current_drug_data_version == ACTIVE
        assert status.current_drug_data_ready_to_use is True
        assert status.last_update_run_error is None

    asyncio.run(scenario())


@pytest.mark.parametrize("allowed_hours", ["outside", "inside", None])
def test_load_jobs_with_nothing_to_import_are_no_running_update(
    isolated_db, monkeypatch, no_remote_update, allowed_hours
):
    """A load job with no queued version only checks the search index."""
    if allowed_hours == "outside":
        _set_allowed_hours(monkeypatch, _hours_without_now())
    elif allowed_hours == "inside":
        _set_allowed_hours(monkeypatch, [_now().hour])
    else:
        _set_allowed_hours(monkeypatch, None)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            # older versions that are not waiting for anything
            _version(OLDER, "done", current_active=False),
            _version(NEXT, "failed"),
        )
        await _add_init_job()
        await _add_init_job()
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.RUNNING,
            tags=["drug-loading"],
            task_params=None,
        )
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.QUEUED,
            tags=["drug-loading", "search-index-rebuild", "drug-import-recovery"],
            task_params={"index_only": True},
        )
        status = await _status()
        assert status.update_running is False
        assert status.update_running_version is None

    asyncio.run(scenario())


def test_index_rebuild_with_a_queued_version_is_no_running_update(
    isolated_db, monkeypatch, no_remote_update
):
    """The index rebuild imports nothing, the version's own load job waits."""
    _set_allowed_hours(monkeypatch, _hours_without_now())

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(NEXT, "queued"),
        )
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.RUNNING,
            tags=["drug-loading", "search-index-rebuild"],
            task_params={"index_only": True},
        )
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.QUEUED,
            tags=["drug-loading", "drug-import-retry", f"version:{NEXT}"],
        )
        status = await _status()
        assert status.update_running is False
        assert status.update_running_version is None

    asyncio.run(scenario())


def test_queued_version_that_waits_for_the_allowed_hours_is_no_running_update(
    isolated_db, monkeypatch, no_remote_update
):
    _set_allowed_hours(monkeypatch, _hours_without_now())

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(NEXT, "queued"),
        )
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.QUEUED,
            tags=["drug-loading", f"version:{NEXT}"],
        )
        status = await _status()
        assert status.update_running is False

    asyncio.run(scenario())


def test_queued_version_older_than_the_active_one_is_no_running_update(
    isolated_db, monkeypatch, no_remote_update
):
    """The loader would only mark such a version as superseded."""
    _set_allowed_hours(monkeypatch, None)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(OLDER, "queued"),
        )
        await _add_init_job()
        status = await _status()
        assert status.update_running is False

    asyncio.run(scenario())


#####
# An update in progress
#####


@pytest.mark.parametrize("state", [WorkerJobState.RUNNING, WorkerJobState.QUEUED])
def test_download_job_is_a_running_update(isolated_db, monkeypatch, state):
    # the release is still offered by the remote source until it is registered
    _patch_remote_latest(monkeypatch, NEXT)
    _set_allowed_hours(monkeypatch, _hours_without_now())

    async def scenario():
        await _add(_version(ACTIVE, "done", current_active=True))
        await _add_init_job()
        await _add_job(
            Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
            state,
            tags=["drug-data-download", f"version:{NEXT}"],
            task_params={"version": NEXT},
        )
        status = await _status()
        assert status.update_running is True
        assert status.update_running_version == NEXT
        # the release being downloaded is not offered a second time
        assert status.update_available is False
        assert status.update_available_version is None

    asyncio.run(scenario())


def test_download_job_without_a_version_names_the_available_update(isolated_db, monkeypatch):
    _patch_remote_latest(monkeypatch, NEXT)

    async def scenario():
        await _add(_version(ACTIVE, "done", current_active=True))
        await _add_job(
            Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
            WorkerJobState.RUNNING,
            tags=["drug-data-download"],
        )
        status = await _status()
        assert status.update_running is True
        assert status.update_running_version == NEXT

    asyncio.run(scenario())


def test_running_import_is_a_running_update(isolated_db, monkeypatch, no_remote_update):
    """Outside the allowed hours too: an import that runs is not stopped."""
    _set_allowed_hours(monkeypatch, _hours_without_now())

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(NEXT, "running"),
        )
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.RUNNING,
            tags=["drug-loading", f"version:{NEXT}"],
        )
        status = await _status()
        assert status.update_running is True
        assert status.update_running_version == NEXT
        assert status.current_drug_data_version == ACTIVE

    asyncio.run(scenario())


@pytest.mark.parametrize("load_job_state", [WorkerJobState.QUEUED, WorkerJobState.RUNNING])
@pytest.mark.parametrize("allowed_hours", ["inside", None])
def test_queued_version_with_its_load_job_about_to_run_is_a_running_update(
    isolated_db, monkeypatch, no_remote_update, load_job_state, allowed_hours
):
    _set_allowed_hours(monkeypatch, [_now().hour] if allowed_hours == "inside" else None)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(NEXT, "queued"),
        )
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            load_job_state,
            tags=["drug-loading", f"version:{NEXT}"],
        )
        status = await _status()
        assert status.update_running is True
        assert status.update_running_version == NEXT

    asyncio.run(scenario())


def test_load_job_started_by_a_user_outside_the_allowed_hours_is_a_running_update(
    isolated_db, monkeypatch, no_remote_update
):
    _set_allowed_hours(monkeypatch, _hours_without_now())
    admin_id = uuid.uuid4()

    async def scenario():
        await _add_user(admin_id)
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(NEXT, "queued"),
        )
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.QUEUED,
            tags=["drug-loading", f"version:{NEXT}"],
            user_id=admin_id,
        )
        status = await _status()
        assert status.update_running is True
        assert status.update_running_version == NEXT

    asyncio.run(scenario())


def test_first_import_outside_the_allowed_hours_is_a_running_update(
    isolated_db, monkeypatch, no_remote_update
):
    """Without drug data the job runner does not hold the first import back."""
    _set_allowed_hours(monkeypatch, _hours_without_now())

    async def scenario():
        await _add(_version(ACTIVE, "queued"))
        await _add_init_job()
        status = await _status()
        assert status.update_running is True
        assert status.update_running_version == ACTIVE
        assert status.current_drug_data_ready_to_use is False

    asyncio.run(scenario())
