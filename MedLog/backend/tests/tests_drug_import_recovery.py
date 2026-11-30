"""Tests for the recovery of interrupted and failed drug data imports (issue #411).

The production incident: the worker was restarted while it imported a new release.
The dataset version stayed `running` with `current_active` NULL and 200001 of about
920000 drugs, the search index was built from it, and nothing ever touched that
version again. The release counted as imported and was never downloaded again.

`test_stuck_instance_recovers_at_worker_start_without_manual_sql` replays exactly
that state and runs what the worker runs at its start and afterwards. It runs on
SQLite (foreign keys off and on) and, on `--db=postgres` runs, on a scratch
PostgreSQL database (see `isolated_db.py`), where the foreign keys of the deletes
are enforced.

The other tests cover the pieces: the attempt limit in the update check, retries
from local files, queued versions without files or jobs, a new version row per
attempt, the cleaning after a failed import, the loader importing exactly the
queued row and never an older release, a finished but never activated version,
the manual update by an administrator, and the wiring into the worker start and
the automatic update.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional
import asyncio
import datetime
import logging
import re
import uuid

import pytest
from fastapi import Response
from sqlmodel import func, select

from medlogserver.model.__tables__ import all_tables  # noqa: F401  (registers metadata)
from medlogserver.config import Config
from medlogserver.db.drug_data.importers import DRUG_IMPORTERS
from medlogserver.db.drug_data.importers import _base as importer_base
from medlogserver.db.drug_data.importers import mmi_pharmindex
from medlogserver.db.drug_data.importers._base import (
    DrugDataSetImporterCapabilities,
    versions_blocking_update,
)
from medlogserver.db.drug_data.drug_import_recovery import (
    DrugImportRecovery,
    INTERRUPTED_IMPORT_ERROR,
)
from medlogserver.db.drug_data.drug_search.search_module_generic_sql import (
    GenericSQLDrugSearchCache,
    GenericSQLDrugSearchEngine,
    GenericSQLDrugSearchState,
)
from medlogserver.model.drug_data import DrugData, DrugDataSetVersion
from medlogserver.model.drug_data.drug_attr import (
    DrugVal,
    DrugValMulti,
    DrugValMultiRef,
    DrugValRef,
)
from medlogserver.model.drug_data.drug_attr_field_definition import (
    DrugAttrFieldDefinition,
)
from medlogserver.model.drug_data.drug_attr_field_lov_item import DrugAttrFieldLovItem
from medlogserver.model.drug_data.drug_code import DrugCode
from medlogserver.model.drug_data.drug_code_system import DrugCodeSystem
from medlogserver.model.intake import Intake
from medlogserver.model.worker_job import WorkerJob, WorkerJobState
from medlogserver.worker import worker as worker_module
from medlogserver.worker.tasks import Tasks
from medlogserver.worker.tasks import drug_data_auto_updater
from medlogserver.worker.tasks import drug_data_remove_obsolete_drug_entries as cleaner
from medlogserver.worker.tasks import run_ad_hoc_jobs
from medlogserver.worker.tasks.drug_data_load import TaskDrugDataLoading
from medlogserver.worker.tasks.drug_data_update_download import (
    TaskDrugDataUpdateDownload,
)

# the shared throwaway database fixture
from isolated_db import isolated_db, isolated_database  # noqa: F401

config = Config()
# Recovery, loader and update check work on the configured importer's datasets.
IMPORTER = config.DRUG_IMPORTER_PLUGIN
IMPORTER_CLASS = DRUG_IMPORTERS[IMPORTER]
SOURCE_NAME = IMPORTER_CLASS().dataset_name

REF_FIELD = "issue411_recovery_ref"
MULTI_REF_FIELD = "issue411_recovery_multi_ref"
PLAIN_FIELD = "issue411_recovery_plain"
MULTI_FIELD = "issue411_recovery_multi"
CODE_SYSTEM = "ISSUE411_RECOVERY_CODE"

ACTIVE = "20240101"
STUCK = "20250101"
NEWER = "20260101"

ACTIVE_DRUG_COUNT = 5
# The incident stopped after 200001 drugs. 120 is enough for several cleaner batches.
STUCK_DRUG_COUNT = 120
CUSTOM_DRUG_COUNT = 2
CLEANER_BATCH_SIZE = 50


#####
# Helpers
#####


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _version(
    version: str,
    import_status: str,
    current_active: Optional[bool] = None,
    started: bool = True,
    import_path: Optional[str] = None,
    custom: bool = False,
    import_error: Optional[str] = None,
    **extra,
) -> DrugDataSetVersion:
    return DrugDataSetVersion(
        id=uuid.uuid4(),
        dataset_version=version,
        dataset_source_name=SOURCE_NAME,
        dataset_link=None,
        is_custom_drugs_collection=custom,
        current_active=current_active,
        import_status=import_status,
        import_start_datetime_utc=_now() if started else None,
        import_path=import_path,
        import_error=import_error,
        **extra,
    )


def _custom_collection() -> DrugDataSetVersion:
    return _version("Custom", "done", current_active=False, custom=True)


def _complete_release_dir(base: Path, name: str) -> Path:
    """A directory the default `source_dir_is_complete` accepts."""
    path = Path(base, name)
    path.mkdir(parents=True, exist_ok=True)
    Path(path, "drugs.csv").write_text("id\n1\n")
    return path


async def _add(*rows):
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        session.add_all(rows)
        await session.commit()


async def _field_definitions(session):
    session.add(
        DrugCodeSystem(
            id=CODE_SYSTEM, name="Issue 411 code", country="Germany", importer_name=IMPORTER
        )
    )
    for field_name, is_ref, is_multi in (
        (PLAIN_FIELD, False, False),
        (REF_FIELD, True, False),
        (MULTI_FIELD, False, True),
        (MULTI_REF_FIELD, True, True),
    ):
        session.add(
            DrugAttrFieldDefinition(
                field_name=field_name,
                field_name_display=field_name,
                importer_name=IMPORTER,
                is_reference_list_field=is_ref,
                is_multi_val_field=is_multi,
            )
        )
    await session.commit()


async def _versions(version: Optional[str] = None) -> List[DrugDataSetVersion]:
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        query = select(DrugDataSetVersion).where(
            DrugDataSetVersion.is_custom_drugs_collection == False  # noqa: E712
        )
        if version is not None:
            query = query.where(DrugDataSetVersion.dataset_version == version)
        return list((await session.exec(query)).all())


async def _get(row_id: uuid.UUID) -> DrugDataSetVersion:
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        return (
            await session.exec(
                select(DrugDataSetVersion).where(DrugDataSetVersion.id == row_id)
            )
        ).one()


async def _jobs(task: Optional[Tasks] = None, state: Optional[WorkerJobState] = None):
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.worker_job import WorkerJobCRUD

    async with get_async_session_context() as session:
        async with WorkerJobCRUD.crud_context(session) as crud:
            return await crud.list(filter_task=task, filter_job_state=state)


async def _get_current_active() -> Optional[DrugDataSetVersion]:
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD

    async with get_async_session_context() as session:
        async with DrugDataSetVersionCRUD.crud_context(session) as crud:
            return await crud.get_current_active()


async def _count(model, *where) -> int:
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        query = select(func.count()).select_from(model)
        for condition in where:
            query = query.where(condition)
        return (await session.exec(query)).one()


async def _lov_values(version_id: uuid.UUID) -> Dict[str, set]:
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        items = (
            await session.exec(
                select(DrugAttrFieldLovItem).where(
                    DrugAttrFieldLovItem.drug_dataset_version_fk == version_id
                )
            )
        ).all()
    values: Dict[str, set] = {}
    for item in items:
        values.setdefault(item.field_name, set()).add(item.value)
    return values


def _patch_remote_latest(monkeypatch, version: Optional[str]):
    """Let every importer instance see `version` as the newest remote release."""

    async def remote_latest(self):
        return version

    monkeypatch.setattr(
        IMPORTER_CLASS, "_check_for_remote_latest_dataset_version_cached", remote_latest
    )


async def _update_check(ignore_attempt_limit: bool = False) -> Optional[str]:
    return await IMPORTER_CLASS().check_for_remote_dataset_update_available(
        ignore_attempt_limit=ignore_attempt_limit
    )


def _recovery(**capabilities) -> DrugImportRecovery:
    importer = IMPORTER_CLASS()
    if capabilities:
        importer.capabilities = DrugDataSetImporterCapabilities(**capabilities)
    return DrugImportRecovery(importer=importer)


def _queued(jobs: List[WorkerJob]) -> List[WorkerJob]:
    return [j for j in jobs if j.get_state() == WorkerJobState.QUEUED]


#####
# The stuck instance, end to end
#####


async def _seed_stuck_instance(session, stuck_import_path: str) -> Dict:
    """The state of the affected instance after the interrupted import.

    - V1 is done and active, the custom collection holds a few drugs.
    - V2 is `running` with `current_active` NULL and the drugs written before the
      worker stopped, with rows in every child table and its own reference list
      items: `kept` is used by the drug an intake references, `used` by other
      partial drugs only, `unused` by nobody.
    - The search index was built from V2 (state and cache rows point at it).
    - The loader job of the interrupted import is still marked as running.
    """
    from medlogserver.model.event import Event
    from medlogserver.model.interview import Interview
    from medlogserver.model.study import Study
    from medlogserver.model.user import User

    rows = {
        "active": _version(ACTIVE, "done", current_active=True),
        "stuck": _version(STUCK, "running", import_path=stuck_import_path),
        "custom": _custom_collection(),
    }
    rows["active"].activated_date_datetime_utc = _now()
    session.add_all(rows.values())
    await session.commit()
    await _field_definitions(session)

    lov_values = {"active": ["v1"], "stuck": ["kept", "used", "unused"]}
    for key, values in lov_values.items():
        for field_name in (REF_FIELD, MULTI_REF_FIELD):
            for value in values:
                session.add(
                    DrugAttrFieldLovItem(
                        field_name=field_name,
                        importer_name=IMPORTER,
                        value=value,
                        display=f"{key} {value}",
                        drug_dataset_version_fk=rows[key].id,
                    )
                )
    await session.commit()

    user = User(id=uuid.uuid4(), user_name="issue411-recovery-user")
    study = Study(id=uuid.uuid4(), display_name="Issue 411 Recovery Study")
    session.add_all([user, study])
    await session.commit()
    event_row = Event(id=uuid.uuid4(), name="Issue 411 Event", study_id=study.id)
    session.add(event_row)
    await session.commit()
    interview = Interview(
        id=uuid.uuid4(),
        event_id=event_row.id,
        interviewer_user_id=user.id,
        proband_external_id="ISSUE411",
        interview_start_time_utc=_now(),
        proband_has_taken_meds=True,
    )
    session.add(interview)
    await session.commit()

    drugs = []
    for key, count in (
        ("active", ACTIVE_DRUG_COUNT),
        ("stuck", STUCK_DRUG_COUNT),
        ("custom", CUSTOM_DRUG_COUNT),
    ):
        for i in range(count):
            drug = DrugData(
                id=uuid.uuid4(),
                source_dataset_id=rows[key].id,
                trade_name=f"Issue411 {key} drug {i}",
                is_custom_drug=key == "custom",
                custom_drug_notes=None,
            )
            drugs.append((drug, key, i))
            session.add(drug)
    await session.commit()
    drug_held_by_intake = next(d for d, key, i in drugs if key == "stuck" and i == 0)

    for drug, key, i in drugs:
        if key == "custom":
            continue
        if key == "active":
            lov_value = "v1"
        else:
            lov_value = "kept" if drug is drug_held_by_intake else "used"
        version_id = rows[key].id
        session.add_all(
            [
                DrugVal(drug_id=drug.id, field_name=PLAIN_FIELD, value="v", importer_name=IMPORTER),
                DrugValRef(
                    drug_id=drug.id,
                    field_name=REF_FIELD,
                    value=lov_value,
                    importer_name=IMPORTER,
                    drug_dataset_version_fk=version_id,
                ),
                DrugValMulti(
                    drug_id=drug.id,
                    field_name=MULTI_FIELD,
                    value_index=0,
                    value="v",
                    importer_name=IMPORTER,
                ),
                DrugValMultiRef(
                    drug_id=drug.id,
                    field_name=MULTI_REF_FIELD,
                    value_index=0,
                    value=lov_value,
                    importer_name=IMPORTER,
                    drug_dataset_version_fk=version_id,
                ),
                DrugCode(
                    id=uuid.uuid4(), drug_id=drug.id, code_system_id=CODE_SYSTEM, code=f"{key}{i}"
                ),
            ]
        )
    await session.commit()

    # the search index was built from the partial dataset
    for drug, key, i in drugs:
        if key in ("stuck", "custom"):
            session.add(
                GenericSQLDrugSearchCache(
                    id=drug.id,
                    search_index_content=drug.trade_name,
                    search_cache_codes="",
                    is_custom_drug=key == "custom",
                )
            )
    session.add(
        GenericSQLDrugSearchState(
            index_build_up_in_process=False,
            last_index_build_at=_now(),
            last_index_build_based_on_drug_datasetversion_id=rows["stuck"].id,
            index_item_count=STUCK_DRUG_COUNT + CUSTOM_DRUG_COUNT,
        )
    )
    session.add(
        Intake(
            id=uuid.uuid4(),
            drug_id=drug_held_by_intake.id,
            interview_id=interview.id,
            consumed_meds_today="YES",
            is_activeingredient_equivalent_choice=False,
        )
    )
    # the loader job of the interrupted import
    session.add(
        WorkerJob(
            id=uuid.uuid4(),
            task_name=Tasks.DRUG_DATA_LOAD.name,
            task_params=None,
            tags=["drug-loading", f"version:{STUCK}"],
            user_id=None,
            run_started_at=_now(),
        )
    )
    await session.commit()
    return {"rows": rows, "drug_held_by_intake": drug_held_by_intake.id}


async def _child_counts_of(drug_ids) -> Dict[str, int]:
    drug_ids = list(drug_ids)
    return {
        "attr": await _count(DrugVal, DrugVal.drug_id.in_(drug_ids)),
        "attr_ref": await _count(DrugValRef, DrugValRef.drug_id.in_(drug_ids)),
        "attr_multi": await _count(DrugValMulti, DrugValMulti.drug_id.in_(drug_ids)),
        "attr_multi_ref": await _count(DrugValMultiRef, DrugValMultiRef.drug_id.in_(drug_ids)),
        "code": await _count(DrugCode, DrugCode.drug_id.in_(drug_ids)),
    }


async def _drug_ids_of(version_id: uuid.UUID) -> List[uuid.UUID]:
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        return list(
            (
                await session.exec(
                    select(DrugData.id).where(DrugData.source_dataset_id == version_id)
                )
            ).all()
        )


async def _cached_drug_sources() -> Dict[uuid.UUID, int]:
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        rows = await session.exec(
            select(DrugData.source_dataset_id, func.count(GenericSQLDrugSearchCache.id))
            .join(DrugData, DrugData.id == GenericSQLDrugSearchCache.id)
            .group_by(DrugData.source_dataset_id)
        )
        return {source_id: count for source_id, count in rows.all()}


async def _index_state() -> GenericSQLDrugSearchState:
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        return (await session.exec(select(GenericSQLDrugSearchState))).one()


async def _update_status():
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD
    from medlogserver.db.drug_data.drug_update_handler.drug_updater_handler import (
        DrugUpdateHandler,
    )
    from medlogserver.db.worker_job import WorkerJobCRUD

    async with get_async_session_context() as session:
        async with (
            DrugDataSetVersionCRUD.crud_context(session) as version_crud,
            WorkerJobCRUD.crud_context(session) as job_crud,
        ):
            return await DrugUpdateHandler().get_drug_update_status(version_crud, job_crud)


def test_stuck_instance_recovers_at_worker_start_without_manual_sql(
    isolated_db, tmp_path, monkeypatch
):
    """An instance stuck on a partial dataset heals with the update alone.

    Runs the worker start (fencing, recovery) and then the queued jobs the way
    the ad-hoc runner does, outside DRUG_DATA_IMPORT_ALLOWED_HOURS.
    """
    from medlogserver.db._session import get_async_session_context
    from medlogserver.worker.tasks.run_ad_hoc_jobs import WorkerAdHocJobRunner

    monkeypatch.setattr(cleaner, "_DELETE_BATCH_SIZE", CLEANER_BATCH_SIZE)
    # the default storage under /tmp was wiped by the container restart
    gone_path = str(tmp_path / "gone" / STUCK)
    _patch_remote_latest(monkeypatch, STUCK)
    # the index rebuild must not wait for the import hours
    outside_hours = [(_now().hour + 12) % 24]
    monkeypatch.setattr(run_ad_hoc_jobs.config, "DRUG_DATA_IMPORT_ALLOWED_HOURS", outside_hours)
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB", True)

    async def scenario():
        async with get_async_session_context() as session:
            seeded = await _seed_stuck_instance(session, gone_path)
        rows = seeded["rows"]
        stuck_drug_ids = await _drug_ids_of(rows["stuck"].id)
        assert len(stuck_drug_ids) == STUCK_DRUG_COUNT

        # before: the release counts as imported, nothing would ever happen
        assert await _update_check() is None
        assert (await _get_current_active()).id == rows["active"].id
        assert await GenericSQLDrugSearchEngine().index_ready() is False

        # worker start
        await worker_module._fence_stale_running_jobs()
        await worker_module._recover_drug_imports()

        stuck = await _get(rows["stuck"].id)
        assert stuck.import_status == "failed"
        assert stuck.current_active is None
        assert stuck.import_start_datetime_utc is not None
        assert stuck.import_error == INTERRUPTED_IMPORT_ERROR.format(
            drug_count=STUCK_DRUG_COUNT
        )
        active = await _get(rows["active"].id)
        assert (active.import_status, active.current_active) == ("done", True)

        queued_loads = _queued(await _jobs(Tasks.DRUG_DATA_LOAD))
        assert len(queued_loads) == 1
        assert queued_loads[0].task_params == {"index_only": True}
        assert len(_queued(await _jobs(Tasks.DRUG_DATA_CLEANING))) == 1
        assert await _jobs(Tasks.DRUG_DATA_UPDATE_DOWNLOAD) == []
        fenced = await _jobs(Tasks.DRUG_DATA_LOAD, WorkerJobState.FAILED)
        assert len(fenced) == 1 and "closedByWorkerRestart" in fenced[0].tags

        # the release is offered for download again. The automatic update will
        # download it, so the interrupted import is no error for the users yet.
        assert await _update_check() == STUCK
        status = await _update_status()
        assert status.update_available is True
        assert status.current_drug_data_version == ACTIVE
        assert status.last_update_run_error is None

        # a second worker start right away changes nothing and queues nothing
        report = await _recovery().recover_after_worker_start()
        assert not report.changed_anything
        assert len(_queued(await _jobs(Tasks.DRUG_DATA_LOAD))) == 1
        assert len(_queued(await _jobs(Tasks.DRUG_DATA_CLEANING))) == 1

        # the worker runs the queued jobs
        await WorkerAdHocJobRunner(delete_finished_jobs_after_n_minutes=None).run()
        for job in await _jobs():
            assert job.get_state() == WorkerJobState.SUCCESS or job.id == fenced[0].id, (
                job.task_name,
                job.last_error,
            )

        # the search is back on the complete dataset
        state = await _index_state()
        assert state.last_index_build_based_on_drug_datasetversion_id == rows["active"].id
        assert await GenericSQLDrugSearchEngine().index_ready() is True
        assert await _cached_drug_sources() == {
            rows["active"].id: ACTIVE_DRUG_COUNT,
            rows["custom"].id: CUSTOM_DRUG_COUNT,
        }

        # of the partial dataset only the drug an intake uses is left, with its rows
        assert await _drug_ids_of(rows["stuck"].id) == [seeded["drug_held_by_intake"]]
        assert await _child_counts_of([seeded["drug_held_by_intake"]]) == {
            "attr": 1,
            "attr_ref": 1,
            "attr_multi": 1,
            "attr_multi_ref": 1,
            "code": 1,
        }
        assert await _child_counts_of(stuck_drug_ids) == await _child_counts_of(
            [seeded["drug_held_by_intake"]]
        )
        # and only the reference list items that drug uses
        assert await _lov_values(rows["stuck"].id) == {
            REF_FIELD: {"kept"},
            MULTI_REF_FIELD: {"kept"},
        }
        stuck = await _get(rows["stuck"].id)
        assert stuck.cleaned_date_datetime_utc is not None
        assert stuck.import_status == "failed"

        # the complete dataset is untouched
        active_drug_ids = await _drug_ids_of(rows["active"].id)
        assert len(active_drug_ids) == ACTIVE_DRUG_COUNT
        assert await _child_counts_of(active_drug_ids) == {
            name: ACTIVE_DRUG_COUNT
            for name in ("attr", "attr_ref", "attr_multi", "attr_multi_ref", "code")
        }
        assert await _lov_values(rows["active"].id) == {
            REF_FIELD: {"v1"},
            MULTI_REF_FIELD: {"v1"},
        }
        assert len(await _drug_ids_of(rows["custom"].id)) == CUSTOM_DRUG_COUNT
        assert (await _get_current_active()).id == rows["active"].id

        # one attempt is used up, the release is still offered
        assert await _update_check() == STUCK

        # the next worker start finds nothing left to do
        report = await _recovery().recover_after_worker_start()
        assert not report.changed_anything
        assert _queued(await _jobs()) == []

    asyncio.run(scenario())


def test_stuck_instance_with_its_files_serves_the_search_during_the_retry(
    isolated_db, tmp_path, monkeypatch
):
    """The files of the interrupted release survived the restart (persistent storage).

    The recovery queues a retry of the import next to the index rebuild. The
    rebuild from the complete dataset runs first, so the search works again during
    the whole retry and not only after it.
    """
    from medlogserver.db._session import get_async_session_context
    from medlogserver.worker.tasks.run_ad_hoc_jobs import WorkerAdHocJobRunner

    _patch_remote_latest(monkeypatch, STUCK)
    monkeypatch.setattr(run_ad_hoc_jobs.config, "DRUG_DATA_IMPORT_ALLOWED_HOURS", None)
    calls = []
    index_ready_during_import = []
    fake_import = _fake_run_import(3, False, calls)

    async def run_import(self):
        index_ready_during_import.append(await GenericSQLDrugSearchEngine().index_ready())
        await fake_import(self)

    monkeypatch.setattr(IMPORTER_CLASS, "run_import", run_import)

    async def scenario():
        release = str(_complete_release_dir(tmp_path, STUCK))
        async with get_async_session_context() as session:
            seeded = await _seed_stuck_instance(session, release)
        rows = seeded["rows"]

        await worker_module._fence_stale_running_jobs()
        report = await _recovery().recover_after_worker_start()

        assert report.retry_version is not None
        queued_loads = _queued(await _jobs(Tasks.DRUG_DATA_LOAD))
        assert sorted(bool((j.task_params or {}).get("index_only")) for j in queued_loads) == [
            False,
            True,
        ]
        picked = await WorkerAdHocJobRunner()._pick_up_queued_jobs()
        assert picked[0].task_params == {"index_only": True}

        await WorkerAdHocJobRunner(delete_finished_jobs_after_n_minutes=None).run()

        # the search was built from the complete dataset before the retry started
        assert index_ready_during_import == [True]
        assert calls == [report.retry_version.id]
        retried = await _get(report.retry_version.id)
        assert (retried.import_status, retried.current_active) == ("done", True)
        assert (await _get(rows["active"].id)).current_active is False
        state = await _index_state()
        assert state.last_index_build_based_on_drug_datasetversion_id == retried.id

    asyncio.run(scenario())


def test_fresh_instance_stuck_on_its_first_import_recovers(isolated_db, tmp_path, monkeypatch):
    """No complete dataset at all: the first import was interrupted."""
    from medlogserver.db._session import get_async_session_context

    _patch_remote_latest(monkeypatch, ACTIVE)

    async def scenario():
        async with get_async_session_context() as session:
            stuck = _version(ACTIVE, "running", import_path=str(tmp_path / "gone"))
            session.add(stuck)
            await session.commit()
            session.add(
                DrugData(
                    id=uuid.uuid4(),
                    source_dataset_id=stuck.id,
                    trade_name="partial",
                    is_custom_drug=False,
                    custom_drug_notes=None,
                )
            )
            session.add(
                GenericSQLDrugSearchState(
                    last_index_build_at=_now(),
                    last_index_build_based_on_drug_datasetversion_id=stuck.id,
                )
            )
            await session.commit()
        assert await _update_check() is None

        report = await _recovery().recover_after_worker_start()

        assert [r.id for r in report.interrupted_versions] == [stuck.id]
        assert (await _get(stuck.id)).import_status == "failed"
        assert await _get_current_active() is None
        # nothing to build an index from, but the partial rows go
        assert _queued(await _jobs(Tasks.DRUG_DATA_LOAD)) == []
        assert len(_queued(await _jobs(Tasks.DRUG_DATA_CLEANING))) == 1
        assert await _update_check() == ACTIVE

    asyncio.run(scenario())


def test_interrupted_index_build_lock_is_reset_at_worker_start(isolated_db):
    """At worker start no index build can be running, a set lock is stale."""

    async def scenario():
        active = _version(ACTIVE, "done", current_active=True)
        await _add(active)
        await _add(
            GenericSQLDrugSearchState(
                index_build_up_in_process=True,
                index_build_started_at=_now(),
                last_index_build_based_on_drug_datasetversion_id=active.id,
            )
        )
        report = await _recovery().recover_after_worker_start()
        assert report.stale_index_lock_reset is True
        state = await _index_state()
        assert state.index_build_up_in_process is False
        assert state.last_index_build_based_on_drug_datasetversion_id is None
        loads = _queued(await _jobs(Tasks.DRUG_DATA_LOAD))
        assert [j.task_params for j in loads] == [{"index_only": True}]

    asyncio.run(scenario())


#####
# Update check and attempt limit
#####


def _row(version, status, started=True):
    return SimpleNamespace(
        dataset_version=version,
        import_status=status,
        import_start_datetime_utc=_now() if started else None,
    )


@pytest.mark.parametrize(
    "rows,ignore,expected",
    [
        ([_row(ACTIVE, "done"), _row(STUCK, "running")], False, {ACTIVE, STUCK}),
        ([_row(ACTIVE, "done"), _row(STUCK, "queued")], False, {ACTIVE, STUCK}),
        ([_row(ACTIVE, "done")] + [_row(STUCK, "failed")] * 2, False, {ACTIVE}),
        ([_row(ACTIVE, "done")] + [_row(STUCK, "failed")] * 3, False, {ACTIVE, STUCK}),
        ([_row(ACTIVE, "done")] + [_row(STUCK, "failed")] * 3, True, {ACTIVE}),
        (
            [_row(ACTIVE, "done")]
            + [_row(STUCK, "failed")] * 2
            + [_row(STUCK, "failed", started=False)] * 2,
            False,
            {ACTIVE},
        ),
        ([_row(STUCK, "failed")], False, set()),
    ],
    ids=[
        "running_blocks",
        "queued_blocks",
        "two_failures_do_not_block",
        "three_failures_block",
        "limit_ignored",
        "never_started_failures_do_not_count",
        "only_failures",
    ],
)
def test_versions_blocking_update(rows, ignore, expected):
    assert versions_blocking_update(rows, max_attempts=3, ignore_attempt_limit=ignore) == expected


def test_update_check_offers_a_failed_release_until_the_attempt_limit(
    isolated_db, monkeypatch
):
    _patch_remote_latest(monkeypatch, STUCK)
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS", 3)

    async def scenario():
        await _add(_version(ACTIVE, "done", current_active=True))
        assert await _update_check() == STUCK
        await _add(_version(STUCK, "failed"), _version(STUCK, "failed"))
        # never started attempts (files missing, superseded) do not count
        await _add(_version(STUCK, "failed", started=False))
        assert await _update_check() == STUCK
        await _add(_version(STUCK, "failed"))
        assert await _update_check() is None
        assert await _update_check(ignore_attempt_limit=True) == STUCK
        # a newer release is offered whatever happened to the older one
        _patch_remote_latest(monkeypatch, NEWER)
        assert await _update_check() == NEWER

    asyncio.run(scenario())


#####
# Retries
#####


def test_retry_from_complete_local_files_queues_a_new_row_once(
    isolated_db, tmp_path, monkeypatch
):
    _patch_remote_latest(monkeypatch, STUCK)

    async def scenario():
        release = _complete_release_dir(tmp_path, STUCK)
        failed = _version(STUCK, "failed", import_path=str(release), import_error="boom")
        await _add(_version(ACTIVE, "done", current_active=True), failed)

        retry = await _recovery().schedule_retries()

        assert retry is not None
        retry_row, retry_job = retry
        assert retry_row.id != failed.id
        assert (retry_row.dataset_version, retry_row.import_path, retry_row.import_status) == (
            STUCK,
            str(release),
            "queued",
        )
        assert retry_row.current_active is None
        assert {"drug-import-retry", f"version:{STUCK}", f"retryOfDatasetVersionID:{failed.id}"} <= set(retry_job.tags)
        assert (await _get(failed.id)).import_status == "failed"

        # nothing twice, and the queued retry keeps the release from being downloaded
        assert await _recovery().schedule_retries() is None
        assert len(await _versions(STUCK)) == 2
        assert len(_queued(await _jobs(Tasks.DRUG_DATA_LOAD))) == 1
        assert await _update_check() is None

    asyncio.run(scenario())


def test_retry_gives_up_at_the_attempt_limit(isolated_db, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(
        importer_base.config, "DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS", 2
    )
    from medlogserver.db.drug_data import drug_import_recovery

    monkeypatch.setattr(drug_import_recovery.config, "DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS", 2)

    async def scenario():
        release = str(_complete_release_dir(tmp_path, STUCK))
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(STUCK, "failed", import_path=release),
            _version(STUCK, "failed", import_path=release, import_error="Traceback\nRuntimeError: out of disk"),
        )
        with caplog.at_level(logging.ERROR):
            assert await _recovery().schedule_retries() is None
        assert "Giving up on drug data release" in caplog.text
        assert "RuntimeError: out of disk" in caplog.text
        assert len(await _versions(STUCK)) == 2
        assert await _jobs(Tasks.DRUG_DATA_LOAD) == []

    asyncio.run(scenario())


def test_retry_without_local_files_leaves_it_to_the_download(
    isolated_db, tmp_path, monkeypatch, caplog
):
    _patch_remote_latest(monkeypatch, STUCK)

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(STUCK, "failed", import_path=str(tmp_path / "gone")),
        )
        with caplog.at_level(logging.INFO):
            assert await _recovery(can_download_remote_updates=True).schedule_retries() is None
        assert "will be downloaded again" in caplog.text
        assert len(await _versions(STUCK)) == 1
        assert await _update_check() == STUCK

        caplog.clear()
        with caplog.at_level(logging.ERROR):
            assert await _recovery(can_download_remote_updates=False).schedule_retries() is None
        assert "Manual action needed" in caplog.text
        assert len(await _versions(STUCK)) == 1
        assert await _jobs() == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "rows",
    [
        # an older release than the imported one is never retried
        [(NEWER, "done", True), (STUCK, "failed", None)],
        # a newer release is already queued or importing
        [(ACTIVE, "done", True), (STUCK, "failed", None), (NEWER, "queued", None)],
        # the release itself is being imported again
        [(ACTIVE, "done", True), (STUCK, "failed", None), (STUCK, "running", None)],
    ],
    ids=["older_than_active", "newer_release_queued", "already_running"],
)
def test_no_retry_when_superseded_or_in_progress(isolated_db, tmp_path, rows):
    async def scenario():
        release = str(_complete_release_dir(tmp_path, "release"))
        await _add(
            *[
                _version(v, status, current_active=active, import_path=release)
                for v, status, active in rows
            ]
        )
        before = len(await _versions())
        assert await _recovery().schedule_retries() is None
        assert len(await _versions()) == before

    asyncio.run(scenario())


#####
# Queued versions at worker start
#####


def test_queued_versions_without_files_or_without_job_at_worker_start(
    isolated_db, tmp_path
):
    async def scenario():
        release = _complete_release_dir(tmp_path, NEWER)
        without_files = _version(STUCK, "queued", started=False, import_path=str(tmp_path / "gone"))
        without_job = _version(NEWER, "queued", started=False, import_path=str(release))
        await _add(_version(ACTIVE, "done", current_active=True), without_files, without_job)

        report = await _recovery().recover_after_worker_start()

        missing = await _get(without_files.id)
        assert missing.import_status == "failed"
        assert missing.import_start_datetime_utc is None  # not an attempt
        assert "missing or incomplete" in missing.import_error
        assert [r.id for r in report.versions_without_source] == [without_files.id]
        assert (await _get(without_job.id)).import_status == "queued"
        loads = _queued(await _jobs(Tasks.DRUG_DATA_LOAD))
        assert [j for j in loads if f"version:{NEWER}" in j.tags]
        # the failed release without files is not retried locally (nothing to retry from)
        assert not [j for j in loads if f"version:{STUCK}" in j.tags]

        # a second run does not add another loader job
        await _recovery().recover_after_worker_start()
        assert len(_queued(await _jobs(Tasks.DRUG_DATA_LOAD))) == len(loads)

    asyncio.run(scenario())


def test_ensure_drug_dataset_version_creates_a_new_row_next_to_a_failed_one(
    isolated_db, tmp_path
):
    async def scenario():
        failed = _version(STUCK, "failed", import_error="interrupted")
        await _add(failed)

        importer = IMPORTER_CLASS()
        importer.source_dir = _complete_release_dir(tmp_path, STUCK)
        importer.version = STUCK
        new_row = await importer._ensure_drug_dataset_version()
        assert new_row.id != failed.id
        assert new_row.import_status == "queued"
        assert (await _get(failed.id)).import_error == "interrupted"

        # another importer finds the new row, not the failed one, and no error
        again = IMPORTER_CLASS()
        again.source_dir = importer.source_dir
        again.version = STUCK
        assert (await again._ensure_drug_dataset_version()).id == new_row.id
        assert len(await _versions(STUCK)) == 2

    asyncio.run(scenario())


#####
# The loader
#####


def _fake_run_import(drug_count: int, fail: bool, calls: list):
    """A run_import that commits LOV items and drugs like the real ones, then maybe fails."""

    async def run_import(self):
        from medlogserver.db._session import get_async_session_context

        version_row = await self._ensure_drug_dataset_version()
        calls.append(version_row.id)
        async with get_async_session_context() as session:
            session.add(
                DrugAttrFieldLovItem(
                    field_name=REF_FIELD,
                    importer_name=IMPORTER,
                    value="imported",
                    display="imported",
                    drug_dataset_version_fk=version_row.id,
                )
            )
            await session.commit()
            drugs = [
                DrugData(
                    id=uuid.uuid4(),
                    source_dataset_id=version_row.id,
                    trade_name=f"Imported {i}",
                    is_custom_drug=False,
                    custom_drug_notes=None,
                )
                for i in range(drug_count)
            ]
            session.add_all(drugs)
            await session.commit()
            session.add_all(
                [
                    DrugValRef(
                        drug_id=d.id,
                        field_name=REF_FIELD,
                        value="imported",
                        importer_name=IMPORTER,
                        drug_dataset_version_fk=version_row.id,
                    )
                    for d in drugs
                ]
            )
            await session.commit()
        if fail:
            raise RuntimeError("simulated import failure")

    return run_import


async def _run_load_job(task_params=None) -> WorkerJob:
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.worker_job import WorkerJobCRUD
    from medlogserver.model.worker_job import WorkerJobCreate

    async with get_async_session_context() as session:
        async with WorkerJobCRUD.crud_context(session) as crud:
            job = await crud.create(
                WorkerJobCreate(
                    task_name=Tasks.DRUG_DATA_LOAD.name,
                    task_params=task_params,
                    tags=["drug-loading"],
                )
            )
    await TaskDrugDataLoading(job=job, task_params=job.task_params).job_start()
    return next(j for j in await _jobs(Tasks.DRUG_DATA_LOAD) if j.id == job.id)


async def _seed_field_definitions():
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        await _field_definitions(session)


def test_failed_import_queues_cleaning_and_the_cleaner_removes_its_rows(
    isolated_db, tmp_path, monkeypatch
):
    calls = []
    monkeypatch.setattr(IMPORTER_CLASS, "run_import", _fake_run_import(7, True, calls))
    _patch_remote_latest(monkeypatch, STUCK)

    async def scenario():
        await _seed_field_definitions()
        active = _version(ACTIVE, "done", current_active=True)
        queued = _version(
            STUCK, "queued", started=False, import_path=str(_complete_release_dir(tmp_path, STUCK))
        )
        await _add(active, queued)

        job = await _run_load_job()

        assert job.get_state() == WorkerJobState.FAILED
        assert "simulated import failure" in job.last_error
        failed = await _get(queued.id)
        assert failed.import_status == "failed"
        assert failed.current_active is None
        assert failed.import_start_datetime_utc is not None  # an attempt
        assert "simulated import failure" in failed.import_error
        assert len(await _drug_ids_of(queued.id)) == 7
        cleaning_jobs = _queued(await _jobs(Tasks.DRUG_DATA_CLEANING))
        assert len(cleaning_jobs) == 1
        assert (await _get_current_active()).id == active.id

        assert await cleaner.DrugDataRemoveObsoleteDrugDataEntries().drug_data_remove_obsolete_drug_entries()
        assert await _drug_ids_of(queued.id) == []
        assert await _count(DrugValRef, DrugValRef.drug_dataset_version_fk == queued.id) == 0
        assert await _lov_values(queued.id) == {}
        assert (await _get(queued.id)).cleaned_date_datetime_utc is not None
        # retried later, not right away
        assert await _update_check() == STUCK

    asyncio.run(scenario())


def test_loader_imports_exactly_the_queued_row(isolated_db, tmp_path, monkeypatch):
    """The directory name of the files differs from the release name."""
    calls = []
    monkeypatch.setattr(IMPORTER_CLASS, "run_import", _fake_run_import(3, False, calls))

    async def scenario():
        await _seed_field_definitions()
        active = _version(ACTIVE, "done", current_active=True)
        queued = _version(
            STUCK,
            "queued",
            started=False,
            import_path=str(_complete_release_dir(tmp_path, "unwrapped_dir_with_another_name")),
        )
        await _add(active, queued)

        job = await _run_load_job()

        assert job.get_state() == WorkerJobState.SUCCESS, job.last_error
        assert calls == [queued.id]
        imported = await _get(queued.id)
        assert (imported.import_status, imported.current_active) == ("done", True)
        assert [r.id for r in await _versions(STUCK)] == [queued.id]
        assert (await _get(active.id)).current_active is False
        assert (await _get_current_active()).id == queued.id

    asyncio.run(scenario())


def test_loader_never_imports_an_older_or_already_imported_release(
    isolated_db, tmp_path, monkeypatch
):
    calls = []
    monkeypatch.setattr(IMPORTER_CLASS, "run_import", _fake_run_import(1, False, calls))

    async def scenario():
        await _seed_field_definitions()
        release = str(_complete_release_dir(tmp_path, "release"))
        active = _version(STUCK, "done", current_active=True)
        older = _version(ACTIVE, "queued", started=False, import_path=release)
        same = _version(STUCK, "queued", started=False, import_path=release)
        # an instance with an imported dataset always has its custom drug collection
        await _add(active, older, same, _custom_collection())

        job = await _run_load_job()

        assert job.get_state() == WorkerJobState.SUCCESS, job.last_error
        assert calls == []
        for row_id in (older.id, same.id):
            row = await _get(row_id)
            assert row.import_status == "failed"
            assert row.import_error.startswith("Superseded")
            assert row.import_start_datetime_utc is None
            assert row.current_active is None
        assert (await _get_current_active()).id == active.id
        # no new export schema for a dataset that was not imported
        assert await _jobs(Tasks.EXPORT_SCHEMA_BUILD) == []

    asyncio.run(scenario())


def test_index_only_load_imports_nothing_and_queues_nothing(isolated_db, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(IMPORTER_CLASS, "run_import", _fake_run_import(1, False, calls))

    async def scenario():
        active = _version(ACTIVE, "done", current_active=True)
        queued = _version(
            NEWER, "queued", started=False, import_path=str(_complete_release_dir(tmp_path, NEWER))
        )
        await _add(active, queued, _custom_collection())

        job = await _run_load_job(task_params={"index_only": True})

        assert job.get_state() == WorkerJobState.SUCCESS, job.last_error
        assert calls == []
        assert (await _get(queued.id)).import_status == "queued"
        assert [j.id for j in await _jobs()] == [job.id]
        state = await _index_state()
        assert state.last_index_build_based_on_drug_datasetversion_id == active.id

    asyncio.run(scenario())


#####
# A finished version that was never activated
#####


def test_finished_but_never_activated_version_is_activated_at_worker_start(isolated_db):
    """A stop between the old 'done' and 'activate' commits."""

    async def scenario():
        old_active = _version(ACTIVE, "done", current_active=True)
        orphan = _version(NEWER, "done", import_end_datetime_utc=_now())
        older_orphan = _version("20230101", "done")
        await _add(old_active, orphan, older_orphan)

        report = await _recovery().recover_after_worker_start()

        assert report.activated_version.id == orphan.id
        assert (await _get_current_active()).id == orphan.id
        previous = await _get(old_active.id)
        assert previous.current_active is False
        assert previous.disabled_date_datetime_utc is not None
        superseded = await _get(older_orphan.id)
        assert superseded.import_status == "failed"
        assert superseded.import_error.startswith("Superseded")
        assert [j.task_params for j in _queued(await _jobs(Tasks.DRUG_DATA_LOAD))] == [
            {"index_only": True}
        ]
        assert len(_queued(await _jobs(Tasks.DRUG_DATA_CLEANING))) == 1

        # a second start changes nothing
        assert not (await _recovery().recover_after_worker_start()).changed_anything

    asyncio.run(scenario())


def test_import_marked_failed_by_another_worker_is_never_activated(
    isolated_db, tmp_path, monkeypatch
):
    """Two workers at once: the second one's recovery fails the running import.

    The first worker's import must then not activate the version when it ends:
    the second worker's cleaner deletes its rows, and the complete dataset would
    be replaced by a partial one.
    """
    calls = []
    fake_import = _fake_run_import(4, False, calls)

    async def run_import(self):
        await fake_import(self)
        # meanwhile another worker starts and treats the import as interrupted
        await _recovery()._fail_interrupted_imports()

    monkeypatch.setattr(IMPORTER_CLASS, "run_import", run_import)

    async def scenario():
        await _seed_field_definitions()
        active = _version(ACTIVE, "done", current_active=True)
        queued = _version(
            STUCK, "queued", started=False, import_path=str(_complete_release_dir(tmp_path, STUCK))
        )
        await _add(active, queued)

        job = await _run_load_job()

        assert job.get_state() == WorkerJobState.FAILED
        assert "is not activated" in job.last_error
        assert calls == [queued.id]
        not_activated = await _get(queued.id)
        assert not_activated.import_status == "failed"
        assert not_activated.current_active is None
        assert not_activated.import_error.startswith("Import interrupted")
        still_active = await _get(active.id)
        assert (still_active.import_status, still_active.current_active) == ("done", True)
        assert still_active.disabled_date_datetime_utc is None
        assert (await _get_current_active()).id == active.id
        # its rows are removed
        assert len(_queued(await _jobs(Tasks.DRUG_DATA_CLEANING))) == 1

    asyncio.run(scenario())


def test_recovery_activation_is_refused_when_the_status_changed(isolated_db):
    async def scenario():
        active = _version(ACTIVE, "done", current_active=True)
        failed = _version(NEWER, "failed")
        await _add(active, failed)

        with pytest.raises(importer_base.DrugDatasetActivationRefused):
            await _recovery()._activate(failed)

        assert (await _get(failed.id)).current_active is None
        assert (await _get_current_active()).id == active.id

    asyncio.run(scenario())


def test_recovery_queues_the_export_schema_build_for_the_active_version(isolated_db):
    """An import was stopped after its activation, before its follow-up jobs."""

    async def scenario():
        replaced = _version(ACTIVE, "done", current_active=False)
        active = _version(NEWER, "done", current_active=True, activated_date_datetime_utc=_now())
        await _add(replaced, active)

        report = await _recovery().recover_after_worker_start()

        builds = _queued(await _jobs(Tasks.EXPORT_SCHEMA_BUILD))
        assert len(builds) == 1
        assert builds[0].id in [j.id for j in report.queued_jobs]

        # queued once
        await _recovery().recover_after_worker_start()
        assert len(_queued(await _jobs(Tasks.EXPORT_SCHEMA_BUILD))) == 1

    asyncio.run(scenario())


def test_finished_but_never_activated_older_version_is_superseded(isolated_db):
    async def scenario():
        active = _version(NEWER, "done", current_active=True)
        orphan = _version(STUCK, "done")
        await _add(active, orphan)

        report = await _recovery().recover_after_worker_start()

        assert report.activated_version is None
        assert (await _get_current_active()).id == active.id
        assert (await _get(orphan.id)).import_status == "failed"

    asyncio.run(scenario())


#####
# Cleaner selection
#####


def test_cleaner_selects_replaced_and_failed_versions_only(isolated_db):
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        rows = {
            "active": _version("1", "done", current_active=True),
            "replaced": _version("2", "done", current_active=False),
            "failed": _version("3", "failed"),
            "failed_cleaned": _version("4", "failed", cleaned_date_datetime_utc=_now()),
            "queued": _version("5", "queued", started=False),
            "running": _version("6", "running"),
            "custom": _version("Custom", "done", current_active=False, custom=True),
        }
        await _add(*rows.values())
        async with get_async_session_context() as session:
            selected = {
                r.id for r in (await session.exec(cleaner.select_dataset_versions_to_clean())).all()
            }
        assert selected == {rows["replaced"].id, rows["failed"].id}

    asyncio.run(scenario())


#####
# Manual update by an administrator
#####


def test_admin_update_ignores_the_attempt_limit_and_the_download_does_not_check_again(
    isolated_db, tmp_path, monkeypatch
):
    from medlogserver.api.routes import routes_drug_db_updater
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD
    from medlogserver.db.drug_data.drug_update_handler.drug_updater_handler import (
        DrugUpdateHandler,
    )
    from medlogserver.db.worker_job import WorkerJobCRUD

    _patch_remote_latest(monkeypatch, STUCK)
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS", 3)
    monkeypatch.setattr(
        routes_drug_db_updater.config, "DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB", True
    )

    async def scenario():
        await _add(
            _version(ACTIVE, "done", current_active=True),
            *[_version(STUCK, "failed", import_error=f"error {i}") for i in range(3)],
        )

        # the status (and the automatic update) keep the limit
        status = await _update_status()
        assert status.update_available is False
        assert status.last_update_run_error.startswith("error")
        async with get_async_session_context() as session:
            async with (
                DrugDataSetVersionCRUD.crud_context(session) as version_crud,
                WorkerJobCRUD.crud_context(session) as job_crud,
            ):
                await DrugUpdateHandler().trigger_drug_update_active(version_crud, job_crud)
        assert await _jobs(Tasks.DRUG_DATA_UPDATE_DOWNLOAD) == []

        # the admin route does not
        response = Response()
        async with get_async_session_context() as session:
            async with (
                DrugDataSetVersionCRUD.crud_context(session) as version_crud,
                WorkerJobCRUD.crud_context(session) as job_crud,
            ):
                result = await routes_drug_db_updater.trigger_drug_update_active(
                    response=response,
                    user=SimpleNamespace(id=None),
                    is_admin=True,
                    drug_dataset_version_crud=version_crud,
                    worker_job_crud=job_crud,
                )
        assert response.status_code == 201
        assert result.update_running is True
        downloads = await _jobs(Tasks.DRUG_DATA_UPDATE_DOWNLOAD)
        assert len(downloads) == 1
        assert downloads[0].task_params == {"version": STUCK}

        # the download job fetches that release without asking the check again
        release = _complete_release_dir(tmp_path, STUCK)

        async def must_not_check(self, *args, **kwargs):
            raise AssertionError("the download must not run the update check")

        async def download(self, version=None):
            assert version == STUCK
            self.source_dir = release
            self.version = version
            return self

        monkeypatch.setattr(IMPORTER_CLASS, "check_for_remote_dataset_update_available", must_not_check)
        monkeypatch.setattr(IMPORTER_CLASS, "download_remote_dataset_update", download)
        await TaskDrugDataUpdateDownload(job=downloads[0], task_params=downloads[0].task_params).job_start()
        download_job = (await _jobs(Tasks.DRUG_DATA_UPDATE_DOWNLOAD))[0]
        assert download_job.get_state() == WorkerJobState.SUCCESS, download_job.last_error

        stuck_rows = await _versions(STUCK)
        assert sorted(r.import_status for r in stuck_rows) == ["failed"] * 3 + ["queued"]
        loads = _queued(await _jobs(Tasks.DRUG_DATA_LOAD))
        assert len(loads) == 1 and f"version:{STUCK}" in loads[0].tags

    asyncio.run(scenario())


def test_admin_update_starts_an_import_that_waits_for_the_allowed_hours(
    isolated_db, tmp_path, monkeypatch
):
    """The recovery queued a retry outside the window, an administrator starts it."""
    from medlogserver.api.routes import routes_drug_db_updater
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD
    from medlogserver.db.worker_job import WorkerJobCRUD

    _patch_remote_latest(monkeypatch, STUCK)
    monkeypatch.setattr(
        routes_drug_db_updater.config, "DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB", True
    )
    outside_hours = [(_now().hour + 12) % 24]
    monkeypatch.setattr(run_ad_hoc_jobs.config, "DRUG_DATA_IMPORT_ALLOWED_HOURS", outside_hours)
    admin_id = uuid.uuid4()

    async def scenario():
        from medlogserver.model.user import User

        await _add(User(id=admin_id, user_name="issue411-admin"))
        await _add(
            _version(ACTIVE, "done", current_active=True),
            _version(STUCK, "failed", import_path=str(_complete_release_dir(tmp_path, STUCK))),
        )
        await _recovery().recover_after_worker_start()
        [retry_job] = [
            j for j in _queued(await _jobs(Tasks.DRUG_DATA_LOAD)) if not j.task_params
        ]
        assert retry_job.user_id is None
        assert run_ad_hoc_jobs.drug_data_load_must_wait(
            retry_job, run_ad_hoc_jobs.config, _now(), has_active_dataset=True
        )

        response = Response()
        async with get_async_session_context() as session:
            async with (
                DrugDataSetVersionCRUD.crud_context(session) as version_crud,
                WorkerJobCRUD.crud_context(session) as job_crud,
            ):
                result = await routes_drug_db_updater.trigger_drug_update_active(
                    response=response,
                    user=SimpleNamespace(id=admin_id),
                    is_admin=True,
                    drug_dataset_version_crud=version_crud,
                    worker_job_crud=job_crud,
                )

        assert response.status_code == 201
        assert result.update_running is True
        # no second download of a release that is already on disk
        assert await _jobs(Tasks.DRUG_DATA_UPDATE_DOWNLOAD) == []
        [started] = [j for j in await _jobs(Tasks.DRUG_DATA_LOAD) if j.id == retry_job.id]
        assert started.user_id == admin_id
        assert not run_ad_hoc_jobs.drug_data_load_must_wait(
            started, run_ad_hoc_jobs.config, _now(), has_active_dataset=True
        )
        # the index rebuild is no import and keeps running on its own
        index_jobs = [
            j for j in await _jobs(Tasks.DRUG_DATA_LOAD) if (j.task_params or {}).get("index_only")
        ]
        assert all(j.user_id is None for j in index_jobs)

    asyncio.run(scenario())


#####
# Wiring: worker start and automatic update
#####


def test_worker_start_runs_recovery_after_fencing_and_before_the_scheduler(
    request, tmp_path, monkeypatch, caplog
):
    from medlogserver.db.drug_data import drug_import_recovery

    calls = []

    def recorder(name, raises=None):
        async def record(*args, **kwargs):
            calls.append(name)
            if raises:
                raise raises

        return record

    class RecordingScheduler(worker_module.AsyncIOScheduler):
        def __init__(self, *args, **kwargs):
            calls.append("scheduler")
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(worker_module, "_wait_for_datascheme_healthy", recorder("wait"))
    monkeypatch.setattr(worker_module, "_fence_stale_running_jobs", recorder("fence"))
    monkeypatch.setattr(worker_module, "AsyncIOScheduler", RecordingScheduler)
    monkeypatch.setattr(
        drug_import_recovery.DrugImportRecovery,
        "recover_after_worker_start",
        recorder("recover"),
    )

    with isolated_database("sqlite_fk_off", request, tmp_path, monkeypatch):
        scheduler = asyncio.run(worker_module._inital_setup_scheduled_background_tasks())
        assert scheduler is not None
        assert calls == ["wait", "fence", "recover", "scheduler"]

        # an error in the recovery is logged and does not stop the worker
        calls.clear()
        monkeypatch.setattr(
            drug_import_recovery.DrugImportRecovery,
            "recover_after_worker_start",
            recorder("recover", raises=RuntimeError("recovery broke")),
        )
        with caplog.at_level(logging.ERROR):
            scheduler = asyncio.run(worker_module._inital_setup_scheduled_background_tasks())
        assert scheduler is not None
        assert calls == ["wait", "fence", "recover", "scheduler"]
        assert "recovery broke" in caplog.text


@pytest.mark.parametrize("auto_update", [True, False])
def test_auto_updater_schedules_retries_before_the_update_check(monkeypatch, auto_update):
    from medlogserver.db.drug_data import drug_import_recovery

    calls = []

    async def schedule_retries(self):
        calls.append("retries")

    async def trigger_update(self, parent_job_id):
        calls.append("update")

    monkeypatch.setattr(drug_data_auto_updater.config, "DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB", auto_update)
    monkeypatch.setattr(drug_import_recovery.DrugImportRecovery, "schedule_retries", schedule_retries)
    monkeypatch.setattr(drug_data_auto_updater.DrugDataAutoUpdater, "trigger_update", trigger_update)

    task = drug_data_auto_updater.TaskDrugDataAutoUpdater(job=SimpleNamespace(id=uuid.uuid4()))
    asyncio.run(task.work())
    assert calls == (["retries", "update"] if auto_update else [])


def test_auto_updater_checks_for_updates_even_if_scheduling_retries_fails(monkeypatch):
    from medlogserver.db.drug_data import drug_import_recovery

    calls = []

    async def schedule_retries(self):
        raise RuntimeError("broken")

    async def trigger_update(self, parent_job_id):
        calls.append("update")

    monkeypatch.setattr(drug_data_auto_updater.config, "DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB", True)
    monkeypatch.setattr(drug_import_recovery.DrugImportRecovery, "schedule_retries", schedule_retries)
    monkeypatch.setattr(drug_data_auto_updater.DrugDataAutoUpdater, "trigger_update", trigger_update)

    task = drug_data_auto_updater.TaskDrugDataAutoUpdater(job=SimpleNamespace(id=uuid.uuid4()))
    asyncio.run(task.work())
    assert calls == ["update"]


#####
# MMI Pharmindex: when are the local files of a release complete
#####


def _mmi_release_dir(tmp_path: Path) -> Path:
    release = Path(tmp_path, "mmi_release")
    release.mkdir()
    for name in mmi_pharmindex.MMI_REQUIRED_SOURCE_FILES:
        Path(release, name).write_text("ID;NAME\n1;x\n")
    return release


def test_mmi_source_dir_is_complete(tmp_path):
    importer = mmi_pharmindex.MMIPharmindex1_32()
    release = _mmi_release_dir(tmp_path)
    assert asyncio.run(importer.source_dir_is_complete(release)) is True
    assert asyncio.run(importer.source_dir_is_complete(str(release))) is True
    assert asyncio.run(importer.source_dir_is_complete(None)) is False
    assert asyncio.run(importer.source_dir_is_complete(tmp_path / "missing")) is False

    Path(release, "KEYWORD.CSV").write_text("")
    assert asyncio.run(importer.source_dir_is_complete(release)) is False
    Path(release, "KEYWORD.CSV").unlink()
    assert asyncio.run(importer.source_dir_is_complete(release)) is False


def test_mmi_required_source_files_cover_every_file_the_import_reads():
    """Guards the list against a new CSV in run_import that the check would miss."""
    source = Path(mmi_pharmindex.__file__).read_text()
    read_by_import = set(re.findall(r'Path\(src, "([A-Z_]+\.CSV)"\)', source))
    lov_files = set(re.findall(r'lov_source_file(?:: Optional\[str\])? ?= ?"([A-Z_]+\.CSV)"', source))
    lov_files |= set(re.findall(r'additional_lov_source_files=\["([A-Z_]+\.CSV)"\]', source))
    assert read_by_import and lov_files
    assert read_by_import | lov_files <= set(mmi_pharmindex.MMI_REQUIRED_SOURCE_FILES)


def test_default_source_dir_is_complete(tmp_path):
    importer = DRUG_IMPORTERS["DummyDrugImporterV1"]()
    assert asyncio.run(importer.source_dir_is_complete(tmp_path / "missing")) is False
    empty = Path(tmp_path, "empty")
    empty.mkdir()
    assert asyncio.run(importer.source_dir_is_complete(empty)) is False
    assert asyncio.run(importer.source_dir_is_complete(_complete_release_dir(tmp_path, "x"))) is True
