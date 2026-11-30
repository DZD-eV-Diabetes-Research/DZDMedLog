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

The second part covers the start of the web server: an empty
DRUG_TABLE_PROVISIONING_SOURCE_DIR means "not set", and a provisioning directory
only leads to a load job while there is no drug data yet.

The third part covers `last_update_run_error` after a failed or interrupted
import: it is reported only when no automatic retry follows for that release. On
the beta instance the recovery marked an interrupted import as failed, and the
footer showed the failure for minutes (or until the import hours) although the
release was downloaded and imported again right after.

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
from medlogserver.db.drug_data.importers import _base as importer_base
from medlogserver.db.drug_data.importers._base import DrugDataSetImporterCapabilities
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
# a release between the active one and NEXT
BETWEEN = "20261215"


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


async def _trigger_update():
    """What the automatic update of the worker does at an allowed hour."""
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD
    from medlogserver.db.worker_job import WorkerJobCRUD

    async with get_async_session_context() as session:
        async with (
            DrugDataSetVersionCRUD.crud_context(session) as version_crud,
            WorkerJobCRUD.crud_context(session) as job_crud,
        ):
            return await drug_updater_handler.DrugUpdateHandler().trigger_drug_update_active(
                drug_dataset_version_crud=version_crud, worker_job_crud=job_crud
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
    active_end = datetime.datetime(2026, 12, 1, 2, 30)

    async def scenario():
        active = _version(ACTIVE, "done", current_active=True)
        active.import_end_datetime_utc = active_end
        await _add(active, _version(NEXT, "queued"))
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.QUEUED,
            tags=["drug-loading", f"version:{NEXT}"],
        )
        status = await _status()
        assert status.update_running is False
        # the footer shows the active version and when its update ended, the
        # queued version has no end time yet
        assert status.current_drug_data_version == ACTIVE
        assert status.last_update_run_datetime_utc is not None
        assert status.last_update_run_datetime_utc.replace(tzinfo=None) == active_end

    asyncio.run(scenario())


def test_last_update_end_is_the_newest_finished_version(
    isolated_db, monkeypatch, no_remote_update
):
    """Of several rows of the newest finished release, the one that ended last counts."""
    failed_end = datetime.datetime(2027, 1, 2, 1, 0)
    done_end = datetime.datetime(2027, 1, 2, 3, 0)

    async def scenario():
        older = _version(ACTIVE, "done", current_active=False)
        older.import_end_datetime_utc = datetime.datetime(2026, 12, 1, 2, 0)
        failed = _version(NEXT, "failed")
        failed.import_end_datetime_utc = failed_end
        done = _version(NEXT, "done", current_active=True)
        done.import_end_datetime_utc = done_end
        await _add(older, failed, done)
        status = await _status()
        assert status.current_drug_data_version == NEXT
        assert status.last_update_run_datetime_utc.replace(tzinfo=None) == done_end

    asyncio.run(scenario())


def test_no_finished_version_has_no_last_update_end(isolated_db, monkeypatch, no_remote_update):
    async def scenario():
        await _add(_version(ACTIVE, "queued"))
        assert (await _status()).last_update_run_datetime_utc is None

    asyncio.run(scenario())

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


@pytest.mark.parametrize("download_names_its_release", [True, False])
@pytest.mark.parametrize("download_state", [WorkerJobState.QUEUED, WorkerJobState.RUNNING])
def test_release_waiting_for_its_download_during_another_import_is_not_downloaded_twice(
    isolated_db, monkeypatch, download_state, download_names_its_release
):
    """An import of one release runs while the download of a newer one waits.

    The reported update is the running import, but the newer release must not be
    offered again, or the next run of the automatic update queues a second download.
    """
    _patch_remote_latest(monkeypatch, NEXT)
    _set_allowed_hours(monkeypatch, None)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(BETWEEN, "running"),
        )
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.RUNNING,
            tags=["drug-loading", f"version:{BETWEEN}"],
        )
        if download_names_its_release:
            await _add_job(
                Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
                download_state,
                tags=["drug-data-download", f"version:{NEXT}"],
                task_params={"version": NEXT},
            )
        else:
            await _add_job(
                Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
                download_state,
                tags=["drug-data-download"],
            )
        status = await _status()
        assert status.update_running is True
        assert status.update_running_version == BETWEEN
        assert status.update_available is False
        assert status.update_available_version is None

        await _trigger_update()
        assert len(await _jobs(Tasks.DRUG_DATA_UPDATE_DOWNLOAD)) == 1

    asyncio.run(scenario())


def test_download_of_an_older_release_does_not_hide_a_newer_one(isolated_db, monkeypatch):
    """Only a download of the available release itself hides it."""
    _patch_remote_latest(monkeypatch, NEXT)

    async def scenario():
        await _add(_version(ACTIVE, "done", current_active=True))
        await _add_job(
            Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
            WorkerJobState.QUEUED,
            tags=["drug-data-download", f"version:{BETWEEN}"],
            task_params={"version": BETWEEN},
        )
        status = await _status()
        assert status.update_running is True
        assert status.update_running_version == BETWEEN
        assert status.update_available is True
        assert status.update_available_version == NEXT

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


#####
# Start of the web server: the initial drug data load job
#####


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_empty_provisioning_source_dir_means_not_set(value):
    assert Config(DRUG_TABLE_PROVISIONING_SOURCE_DIR=value).DRUG_TABLE_PROVISIONING_SOURCE_DIR is None


def test_provisioning_source_dir_keeps_a_path():
    assert (
        Config(DRUG_TABLE_PROVISIONING_SOURCE_DIR="/data/drugs").DRUG_TABLE_PROVISIONING_SOURCE_DIR
        == "/data/drugs"
    )


def test_empty_provisioning_source_dir_from_the_environment_means_not_set(monkeypatch):
    monkeypatch.setenv("DRUG_TABLE_PROVISIONING_SOURCE_DIR", "")
    assert Config().DRUG_TABLE_PROVISIONING_SOURCE_DIR is None


def _patch_provisioning_dir(monkeypatch, value):
    from medlogserver.db import _init_db

    monkeypatch.setattr(_init_db.config, "DRUG_TABLE_PROVISIONING_SOURCE_DIR", value)


def test_web_start_without_provisioning_dir_queues_no_load_job_when_data_exists(
    isolated_db, monkeypatch, no_remote_update
):
    """The production setup: an empty DRUG_TABLE_PROVISIONING_SOURCE_DIR."""
    from medlogserver.db._init_db import create_inital_drug_data_loader_job

    _patch_provisioning_dir(
        monkeypatch, Config(DRUG_TABLE_PROVISIONING_SOURCE_DIR="").DRUG_TABLE_PROVISIONING_SOURCE_DIR
    )
    _set_allowed_hours(monkeypatch, _hours_without_now())

    async def scenario():
        await _add(_version(ACTIVE, "done", current_active=True))
        for _ in range(3):
            await create_inital_drug_data_loader_job()
        assert await _jobs() == []
        assert (await _status()).update_running is False

    asyncio.run(scenario())


def _patch_remote_check_fails(monkeypatch) -> List[int]:
    """Let the remote update check fail as with an unreachable FTP server.

    Returns:
        A list that gets one entry per remote check.
    """
    calls: List[int] = []

    async def unreachable(self):
        calls.append(1)
        raise ConnectionRefusedError("update source unreachable")

    monkeypatch.setattr(
        IMPORTER_CLASS, "_check_for_remote_latest_dataset_version_cached", unreachable
    )
    return calls


def test_web_start_with_drug_data_does_not_contact_the_update_source(
    isolated_db, monkeypatch
):
    from medlogserver.db._init_db import create_inital_drug_data_loader_job

    _patch_provisioning_dir(monkeypatch, None)
    calls = _patch_remote_check_fails(monkeypatch)

    async def scenario():
        await _add(_version(ACTIVE, "done", current_active=True))
        await create_inital_drug_data_loader_job()
        assert calls == []
        assert await _jobs() == []

    asyncio.run(scenario())


def test_web_start_without_drug_data_survives_an_unreachable_update_source(
    isolated_db, monkeypatch
):
    from medlogserver.db._init_db import create_inital_drug_data_loader_job

    _patch_provisioning_dir(monkeypatch, None)
    calls = _patch_remote_check_fails(monkeypatch)

    async def scenario():
        # raises nothing
        await create_inital_drug_data_loader_job()
        assert calls == [1]
        assert await _jobs() == []

    asyncio.run(scenario())


def test_web_start_without_provisioning_dir_and_without_data_queues_the_download(
    isolated_db, monkeypatch
):
    """A new instance gets its first dataset from the update source."""
    from medlogserver.db._init_db import create_inital_drug_data_loader_job

    _patch_provisioning_dir(monkeypatch, None)
    _patch_remote_latest(monkeypatch, NEXT)

    async def scenario():
        await create_inital_drug_data_loader_job()
        await create_inital_drug_data_loader_job()
        downloads = await _jobs(Tasks.DRUG_DATA_UPDATE_DOWNLOAD)
        assert len(downloads) == 1
        assert downloads[0].task_params == {"version": NEXT}
        assert "init-job" in downloads[0].tags
        assert await _jobs(Tasks.DRUG_DATA_LOAD) == []
        status = await _status()
        assert status.update_running is True
        assert status.update_running_version == NEXT

    asyncio.run(scenario())


def test_web_start_with_provisioning_dir_loads_it_into_an_empty_database_once(
    isolated_db, tmp_path, monkeypatch, no_remote_update
):
    from medlogserver.db._init_db import create_inital_drug_data_loader_job

    provisioning_dir = tmp_path / "provisioning" / ACTIVE
    provisioning_dir.mkdir(parents=True)
    _patch_provisioning_dir(monkeypatch, str(provisioning_dir))

    async def scenario():
        await create_inital_drug_data_loader_job()
        # a restart before the worker ran adds no second job
        await create_inital_drug_data_loader_job()
        loads = await _jobs(Tasks.DRUG_DATA_LOAD)
        assert len(loads) == 1
        assert loads[0].task_params == {"source_dir": str(provisioning_dir)}
        assert "init-job" in loads[0].tags
        assert loads[0].user_id is None

    asyncio.run(scenario())


def test_web_start_with_provisioning_dir_queues_no_load_job_when_data_exists(
    isolated_db, tmp_path, monkeypatch, no_remote_update
):
    from medlogserver.db._init_db import create_inital_drug_data_loader_job

    provisioning_dir = tmp_path / "provisioning" / ACTIVE
    provisioning_dir.mkdir(parents=True)
    _patch_provisioning_dir(monkeypatch, str(provisioning_dir))

    async def scenario():
        await _add(_version(ACTIVE, "done", current_active=True))
        await create_inital_drug_data_loader_job()
        assert await _jobs() == []

    asyncio.run(scenario())


#####
# The error of a failed import, while a retry is pending
#####

INTERRUPTED = (
    "Import interrupted: the background worker stopped before the import finished. "
    "300001 drugs had been imported."
)


def _failed_import(
    version: str, import_path: str, import_error: str = INTERRUPTED, minutes_ago: int = 0
) -> DrugDataSetVersion:
    """A started import of `version` that failed (or was marked failed by the recovery)."""
    moment = _now() - datetime.timedelta(minutes=minutes_ago)
    row = _version(version, "failed")
    row.import_start_datetime_utc = moment - datetime.timedelta(minutes=30)
    row.import_end_datetime_utc = moment
    row.import_path = import_path
    row.import_error = import_error
    return row


def _complete_release_dir(base, name: str) -> str:
    """A directory the default `source_dir_is_complete` accepts."""
    path = base / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "drugs.csv").write_text("id\n1\n")
    return str(path)


def _set_retry_config(monkeypatch, auto_update: bool, max_attempts: int = 3):
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB", auto_update)
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS", max_attempts)


def _patch_importer_cannot_download(monkeypatch):
    original_init = IMPORTER_CLASS.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.capabilities = DrugDataSetImporterCapabilities(
            can_check_for_remote_updates=True,
            can_be_triggered_for_manual_update=True,
            can_download_remote_updates=False,
        )

    monkeypatch.setattr(IMPORTER_CLASS, "__init__", init)


@pytest.mark.parametrize("allowed_hours", ["outside", None])
def test_interrupted_import_waiting_for_its_new_download_is_no_error(
    isolated_db, tmp_path, monkeypatch, allowed_hours
):
    """The beta instance: the recovery marked the interrupted import as failed, its
    files under /tmp were gone, and the automatic update downloads the release again
    (right away, or at the next allowed hour)."""
    _patch_remote_latest(monkeypatch, NEXT)
    _set_allowed_hours(monkeypatch, _hours_without_now() if allowed_hours else None)
    _set_retry_config(monkeypatch, auto_update=True)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _failed_import(NEXT, str(tmp_path / "gone" / NEXT)),
        )
        status = await _status()
        assert status.last_update_run_error is None
        assert status.update_available is True
        assert status.update_available_version == NEXT
        assert status.current_drug_data_version == ACTIVE

    asyncio.run(scenario())


def test_failed_import_with_the_attempts_used_up_is_an_error(
    isolated_db, tmp_path, monkeypatch
):
    _patch_remote_latest(monkeypatch, NEXT)
    _set_allowed_hours(monkeypatch, None)
    _set_retry_config(monkeypatch, auto_update=True, max_attempts=3)
    release = _complete_release_dir(tmp_path, NEXT)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _failed_import(NEXT, release, "first error", minutes_ago=90),
            _failed_import(NEXT, release, "second error", minutes_ago=60),
        )
        # the third attempt is still pending, even with complete files
        assert (await _status()).last_update_run_error is None

        await _add(_failed_import(NEXT, release, "third error", minutes_ago=30))
        status = await _status()
        assert status.last_update_run_error == "third error"
        assert status.update_available is False

    asyncio.run(scenario())


def test_failed_import_without_files_and_without_auto_update_is_an_error(
    isolated_db, tmp_path, monkeypatch
):
    _patch_remote_latest(monkeypatch, NEXT)
    _set_allowed_hours(monkeypatch, None)
    _set_retry_config(monkeypatch, auto_update=False)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _failed_import(NEXT, str(tmp_path / "gone" / NEXT)),
        )
        assert (await _status()).last_update_run_error == INTERRUPTED

    asyncio.run(scenario())


def test_failed_import_without_files_that_the_importer_can_not_download_is_an_error(
    isolated_db, tmp_path, monkeypatch, no_remote_update
):
    _set_allowed_hours(monkeypatch, None)
    _set_retry_config(monkeypatch, auto_update=True)
    _patch_importer_cannot_download(monkeypatch)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _failed_import(NEXT, str(tmp_path / "gone" / NEXT)),
        )
        assert (await _status()).last_update_run_error == INTERRUPTED

    asyncio.run(scenario())


def test_failed_import_with_complete_local_files_is_no_error(
    isolated_db, tmp_path, monkeypatch, no_remote_update
):
    """The next automatic update retries from the local files, even with an
    importer that can not download."""
    _set_allowed_hours(monkeypatch, _hours_without_now())
    _set_retry_config(monkeypatch, auto_update=True)
    _patch_importer_cannot_download(monkeypatch)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _failed_import(NEXT, _complete_release_dir(tmp_path, NEXT)),
        )
        assert (await _status()).last_update_run_error is None

    asyncio.run(scenario())


@pytest.mark.parametrize("importer_can_download", [True, False])
def test_failed_import_with_complete_local_files_without_auto_update_is_an_error(
    isolated_db, tmp_path, monkeypatch, no_remote_update, importer_can_download
):
    """With the automatic update off nothing retries a failed import before the
    next worker start (an interrupted import gets its retry queued by the recovery
    at that start, which the queued row then shows)."""
    _set_allowed_hours(monkeypatch, None)
    _set_retry_config(monkeypatch, auto_update=False)
    if not importer_can_download:
        _patch_importer_cannot_download(monkeypatch)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _failed_import(NEXT, _complete_release_dir(tmp_path, NEXT), "load failed"),
        )
        assert (await _status()).last_update_run_error == "load failed"

    asyncio.run(scenario())


def test_failed_import_with_a_queued_retry_is_no_error(isolated_db, tmp_path, monkeypatch):
    _patch_remote_latest(monkeypatch, NEXT)
    _set_allowed_hours(monkeypatch, _hours_without_now())
    _set_retry_config(monkeypatch, auto_update=False)
    release = _complete_release_dir(tmp_path, NEXT)

    async def scenario():
        retry_row = _version(NEXT, "queued")
        retry_row.import_path = release
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _failed_import(NEXT, release),
            retry_row,
        )
        await _add_job(
            Tasks.DRUG_DATA_LOAD,
            WorkerJobState.QUEUED,
            tags=["drug-loading", "drug-import-retry", f"version:{NEXT}"],
        )
        status = await _status()
        assert status.last_update_run_error is None
        assert status.update_available is False

    asyncio.run(scenario())


def test_failed_download_job_still_reports_its_error(isolated_db, tmp_path, monkeypatch):
    """A failed job (not closed by a worker restart) is reported as before, even
    while a retry of an earlier failed import is pending."""
    from medlogserver.db._session import get_async_session_context

    _patch_remote_latest(monkeypatch, NEXT)
    _set_allowed_hours(monkeypatch, None)
    _set_retry_config(monkeypatch, auto_update=True)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _failed_import(NEXT, str(tmp_path / "gone" / NEXT)),
        )
        job = await _add_job(
            Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
            WorkerJobState.RUNNING,
            tags=["drug-data-download", f"version:{NEXT}"],
            task_params={"version": NEXT},
        )
        job.last_error = "FTP connection refused"
        job.run_finished_at = _now()
        async with get_async_session_context() as session:
            session.add(job)
            await session.commit()
        assert (await _status()).last_update_run_error == "FTP connection refused"

    asyncio.run(scenario())


# a release newer than NEXT
LATER = "20270201"


def _attempts_used_up(version: str, import_path: str) -> List[DrugDataSetVersion]:
    """Three failed, started imports of `version` (the default attempt limit)."""
    return [
        _failed_import(version, import_path, f"error {n}", minutes_ago=90 - 30 * n)
        for n in range(3)
    ]


@pytest.mark.parametrize("download_state", [WorkerJobState.QUEUED, WorkerJobState.RUNNING])
@pytest.mark.parametrize("no_retry_because", ["attempts used up", "auto update off"])
def test_manual_download_of_the_failed_release_is_no_error(
    isolated_db, tmp_path, monkeypatch, no_remote_update, download_state, no_retry_because
):
    """No automatic retry follows, so an administrator starts the update by hand. Its
    download of the failed release is an update in progress, not a failure."""
    _set_allowed_hours(monkeypatch, None)
    gone = str(tmp_path / "gone" / NEXT)
    if no_retry_because == "attempts used up":
        _set_retry_config(monkeypatch, auto_update=True, max_attempts=3)
        failed_rows = _attempts_used_up(NEXT, gone)
        error = "error 2"
    else:
        _set_retry_config(monkeypatch, auto_update=False)
        failed_rows = [_failed_import(NEXT, gone)]
        error = INTERRUPTED

    async def scenario():
        await _add(_version(ACTIVE, "done", current_active=True), *failed_rows)
        assert (await _status()).last_update_run_error == error

        await _add_job(
            Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
            download_state,
            tags=["drug-data-download", f"version:{NEXT}"],
            task_params={"version": NEXT},
        )
        status = await _status()
        assert status.last_update_run_error is None
        assert status.update_running is True
        assert status.update_running_version == NEXT

    asyncio.run(scenario())


def test_download_of_another_release_keeps_the_error(
    isolated_db, tmp_path, monkeypatch, no_remote_update
):
    """Only a download of the failed release (or one that does not name its
    release) hides the failure."""
    _set_allowed_hours(monkeypatch, None)
    _set_retry_config(monkeypatch, auto_update=False)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _failed_import(NEXT, str(tmp_path / "gone" / NEXT)),
        )
        await _add_job(
            Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
            WorkerJobState.QUEUED,
            tags=["drug-data-download", f"version:{OLDER}"],
            task_params={"version": OLDER},
        )
        assert (await _status()).last_update_run_error == INTERRUPTED

    asyncio.run(scenario())


@pytest.mark.parametrize("newer_status", ["queued", "running"])
def test_failed_release_with_a_newer_release_queued_or_importing_is_no_error(
    isolated_db, tmp_path, monkeypatch, no_remote_update, newer_status
):
    """The newer release replaces the failed one, the retry gives the failed one up."""
    _set_allowed_hours(monkeypatch, _hours_without_now())
    _set_retry_config(monkeypatch, auto_update=True, max_attempts=3)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            *_attempts_used_up(NEXT, str(tmp_path / "gone" / NEXT)),
        )
        assert (await _status()).last_update_run_error == "error 2"

        await _add(_version(LATER, newer_status))
        assert (await _status()).last_update_run_error is None

    asyncio.run(scenario())


@pytest.mark.parametrize("auto_update", [True, False])
def test_failed_release_with_a_newer_release_to_download(
    isolated_db, tmp_path, monkeypatch, auto_update
):
    """The attempts of NEXT are used up and the remote offers LATER. The automatic
    update downloads it at the next allowed hour, so the failure of NEXT is no error.
    Without the automatic update an administrator has to act."""
    _patch_remote_latest(monkeypatch, LATER)
    _set_allowed_hours(monkeypatch, _hours_without_now())
    _set_retry_config(monkeypatch, auto_update=auto_update, max_attempts=3)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            *_attempts_used_up(NEXT, str(tmp_path / "gone" / NEXT)),
        )
        status = await _status()
        assert status.update_available_version == LATER
        if auto_update:
            assert status.last_update_run_error is None
        else:
            assert status.last_update_run_error == "error 2"

    asyncio.run(scenario())
