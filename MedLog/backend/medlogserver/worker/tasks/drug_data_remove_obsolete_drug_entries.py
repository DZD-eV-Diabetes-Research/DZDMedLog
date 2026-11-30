from typing import List, Tuple, Type
import time

from sqlmodel import SQLModel, select, and_, or_, delete, col, func
from sqlalchemy.sql.operators import is_


#
from medlogserver.utils import get_now_datetime
from medlogserver.worker.task import TaskBase
from medlogserver.worker.tasks import Tasks
from medlogserver.db._session import get_async_session_context
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.model.worker_job import WorkerJobCreate
from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model.drug_data import DrugData, DrugDataSetVersion
from medlogserver.model.drug_data.drug_attr import (
    DrugVal,
    DrugValMulti,
    DrugValMultiRef,
    DrugValRef,
)
from medlogserver.model.drug_data.drug_attr_field_lov_item import DrugAttrFieldLovItem
from medlogserver.model.drug_data.drug_code import DrugCode
from medlogserver.model.intake import Intake

log = get_logger(modulename="Task:DrugDataSetCleaner")
config = Config()

# Rows deleted per transaction. Keeps WAL pressure and lock duration manageable
# even when cleaning a full drug dataset (100 k+ entries with cascade child rows).
_DELETE_BATCH_SIZE = 50_000

# Upper bound for how long one job run may keep the worker busy. The background
# worker runs all jobs on a single event loop, so while we delete nothing else
# (data exports, ad-hoc jobs) can run. When the budget is used up we stop and
# queue a follow-up job instead of holding the worker hostage. See issue #331.
_MAX_RUN_SECONDS = 15 * 60


def select_dataset_versions_to_clean():
    """Query for the dataset versions whose obsolete drug data the cleaner removes.

    These are versions that were active and got replaced (`current_active` False),
    and versions whose import failed or was interrupted (they keep `current_active`
    NULL, they were never active). A queued or running version is never touched:
    the loader may be writing to it. Custom drug collections are never cleaned.
    """
    return select(DrugDataSetVersion).where(
        and_(
            or_(
                is_(DrugDataSetVersion.current_active, False),
                DrugDataSetVersion.import_status == "failed",
            ),
            or_(
                is_(DrugDataSetVersion.import_status, None),
                DrugDataSetVersion.import_status.not_in(["queued", "running"]),
            ),
            is_(DrugDataSetVersion.is_custom_drugs_collection, False),
            is_(DrugDataSetVersion.cleaned_date_datetime_utc, None),
        )
    )


class DrugDataRemoveObsoleteDrugDataEntries:
    async def drug_data_remove_obsolete_drug_entries(self) -> bool:
        """Delete drug entries of deactivated and of failed drug dataset versions.

        Drugs that an intake references are kept, with their child rows. For a
        failed version the reference list items nothing references any more are
        deleted as well. The version row itself is kept: it records the attempt
        and its error, and kept drugs still point at it.

        Returns:
            bool: True if every such dataset was cleaned completely,
                False if the run stopped early because it ran out of time budget.
        """
        deadline = time.monotonic() + _MAX_RUN_SECONDS
        async with get_async_session_context() as session:
            result_datasets = await session.exec(select_dataset_versions_to_clean())
            for drugdataset in result_datasets.all():
                log.info(
                    f"Clean up {'failed' if drugdataset.import_status == 'failed' else 'deactivated'} "
                    f"DrugDataSetVersion `{drugdataset.dataset_source_name}`.`{drugdataset.id}`"
                )

                # Count orphaned drugs (not referenced by any intake) without loading objects
                obsolete_count = (
                    await session.exec(
                        select(func.count(DrugData.id))
                        .outerjoin(Intake, DrugData.id == Intake.drug_id)
                        .where(DrugData.source_dataset_id == drugdataset.id)
                        .where(is_(Intake.id, None))
                    )
                ).one()

                log.info(
                    f"{obsolete_count} obsolete drug entries remaining for "
                    f"{drugdataset.dataset_source_name} v{drugdataset.dataset_version}. "
                    f"Deleting them in batches of up to {_DELETE_BATCH_SIZE} rows."
                )

                deleted_total = 0
                while True:
                    batch_deleted = await self._delete_one_batch(session, drugdataset)
                    if batch_deleted == 0:
                        if drugdataset.import_status == "failed":
                            lov_items_done = await self._delete_unreferenced_lov_items(
                                session, drugdataset, deadline
                            )
                            if not lov_items_done:
                                log.info(
                                    f"Time budget of {_MAX_RUN_SECONDS}s used up while cleaning the "
                                    f"reference list items of {drugdataset.dataset_source_name} "
                                    f"v{drugdataset.dataset_version}. Stopping here and queueing a "
                                    "follow-up job."
                                )
                                return False
                        # Nothing obsolete left, this dataset is done.
                        drugdataset.cleaned_date_datetime_utc = get_now_datetime()
                        session.add(drugdataset)
                        await session.commit()
                        log.info(
                            f"Dataset {drugdataset.dataset_source_name} "
                            f"v{drugdataset.dataset_version} fully cleaned "
                            f"({deleted_total} rows deleted this run)."
                        )
                        break
                    deleted_total += batch_deleted
                    log.info(
                        f"Deleted {batch_deleted} rows for "
                        f"{drugdataset.dataset_source_name} v{drugdataset.dataset_version} "
                        f"({max(obsolete_count - deleted_total, 0)} remaining)."
                    )
                    if time.monotonic() > deadline:
                        log.info(
                            f"Time budget of {_MAX_RUN_SECONDS}s used up while cleaning "
                            f"{drugdataset.dataset_source_name} v{drugdataset.dataset_version}. "
                            "Stopping here and queueing a follow-up job so the worker "
                            "can process other jobs in the meantime."
                        )
                        return False
        return True

    async def _delete_one_batch(self, session, drugdataset: DrugDataSetVersion) -> int:
        """Delete one batch of obsolete drugs of `drugdataset` including their child rows.

        Returns:
            int: number of deleted `drug` rows. 0 means there is nothing obsolete left.
        """
        # The same sub-select is used for every statement of this batch. It is
        # ordered by the (unique) drug id so all statements operate on exactly the
        # same set of rows, and it is only evaluated against rows that still exist,
        # so the next batch picks up where this one stopped.
        batch = (
            select(DrugData.id)
            .outerjoin(Intake, DrugData.id == Intake.drug_id)
            .where(DrugData.source_dataset_id == drugdataset.id)
            .where(is_(Intake.id, None))
            .order_by(col(DrugData.id))
            .limit(_DELETE_BATCH_SIZE)
        )

        # Child rows are deleted explicitly instead of relying on ON DELETE CASCADE.
        # SQLite runs without `PRAGMA foreign_keys=ON`, so a cascade would silently
        # do nothing there and leave orphans behind. And on PostgreSQL the cascade
        # fires a per-row trigger, while these set based deletes handle the whole
        # batch in one statement each.
        for child_model, child_column in self._child_tables():
            await session.exec(delete(child_model).where(col(child_column).in_(batch)))

        result = await session.exec(delete(DrugData).where(col(DrugData.id).in_(batch)))
        await session.commit()
        return result.rowcount

    async def _delete_unreferenced_lov_items(
        self, session, drugdataset: DrugDataSetVersion, deadline: float
    ) -> bool:
        """Delete the reference list items of `drugdataset` that no drug value uses.

        Only for failed versions: their items were written by an import that never
        finished, and would otherwise end up in the export schema, which lists the
        items of every version. Items that drugs kept for intakes still reference
        stay. One statement per field keeps each statement short. The foreign key
        check of every deleted item looks up the referencing rows through the
        `ix_drug_attr_*ref_val_lov_item_fk` indexes.

        Returns:
            bool: True when done, False when the time budget ran out first.
        """
        lov = DrugAttrFieldLovItem
        field_names = (
            await session.exec(
                select(lov.field_name)
                .where(lov.drug_dataset_version_fk == drugdataset.id)
                .distinct()
            )
        ).all()
        deleted_total = 0
        for index, field_name in enumerate(sorted(field_names)):
            if index > 0 and time.monotonic() > deadline:
                return False
            referenced_by_ref_val = (
                select(DrugValRef.drug_id)
                .where(
                    DrugValRef.drug_dataset_version_fk == lov.drug_dataset_version_fk,
                    DrugValRef.field_name == lov.field_name,
                    DrugValRef.value == lov.value,
                    DrugValRef.importer_name == lov.importer_name,
                )
                .correlate(lov)
                .exists()
            )
            referenced_by_multi_ref_val = (
                select(DrugValMultiRef.drug_id)
                .where(
                    DrugValMultiRef.drug_dataset_version_fk
                    == lov.drug_dataset_version_fk,
                    DrugValMultiRef.field_name == lov.field_name,
                    DrugValMultiRef.value == lov.value,
                    DrugValMultiRef.importer_name == lov.importer_name,
                )
                .correlate(lov)
                .exists()
            )
            result = await session.exec(
                delete(lov).where(
                    lov.drug_dataset_version_fk == drugdataset.id,
                    lov.field_name == field_name,
                    ~referenced_by_ref_val,
                    ~referenced_by_multi_ref_val,
                )
            )
            await session.commit()
            deleted_total += result.rowcount or 0
        log.info(
            f"Deleted {deleted_total} unused reference list items of the failed "
            f"{drugdataset.dataset_source_name} v{drugdataset.dataset_version}."
        )
        return True

    def _child_tables(self) -> List[Tuple[Type[SQLModel], object]]:
        """All tables that reference `drug.id` and have to go when a drug goes."""
        # Imported here because the search module pulls in a large part of the db
        # layer and importing it at module level causes circular imports.
        from medlogserver.db.drug_data.drug_search import GenericSQLDrugSearchCache

        return [
            (DrugVal, DrugVal.drug_id),
            (DrugValRef, DrugValRef.drug_id),
            (DrugValMulti, DrugValMulti.drug_id),
            (DrugValMultiRef, DrugValMultiRef.drug_id),
            (DrugCode, DrugCode.drug_id),
            # The search cache is keyed by the drug id. It only holds rows for the
            # active dataset, but an index build that was interrupted mid-way can
            # leave rows of an obsolete dataset behind. Those would block the drug
            # delete on PostgreSQL, where the foreign key is enforced.
            (GenericSQLDrugSearchCache, GenericSQLDrugSearchCache.id),
        ]


class TaskRemoveOnbsoleteDrugDataEntries(TaskBase):
    async def work(self):
        log.debug(
            "Run Background Task: Remove obsolete unused drug database entries..."
        )
        finished = (
            await DrugDataRemoveObsoleteDrugDataEntries().drug_data_remove_obsolete_drug_entries()
        )
        if not finished:
            await self._queue_follow_up_job()
        log.debug(
            "Done Background Task: Remove obsolete unused drug database entries..."
        )

    async def _queue_follow_up_job(self):
        """Queue another cleaning job to continue where this run stopped."""
        follow_up_job = WorkerJobCreate(
            task_name=Tasks(Tasks.DRUG_DATA_CLEANING).name,
            task_params=None,
            tags=["drug-cleaning", f"continuationOfJobID:{self.job.id}"],
            user_id=self.job.user_id,
        )
        async with get_async_session_context() as session:
            async with WorkerJobCRUD.crud_context(session) as worker_job_crud:
                await worker_job_crud.create(follow_up_job)
        log.info("Queued follow-up DRUG_DATA_CLEANING job to continue the cleanup.")
