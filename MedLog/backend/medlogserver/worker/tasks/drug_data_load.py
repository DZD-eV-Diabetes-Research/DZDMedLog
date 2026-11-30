from typing import List, Dict, Type, Callable, Optional, Tuple
import importlib
import uuid
from pathlib import Path, PurePath
from dataclasses import dataclass
import yaml
import traceback

# internal imports
from medlogserver.db.drug_data.importers.dummy_drugs import (
    DummyDrugImporterV1,
)
from medlogserver.worker.task import TaskBase
import pydantic
import gc

from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.db.drug_data.importers._base import DrugDataSetImporterBase
from medlogserver.utils import to_path, get_default_file_data, get_now_datetime
from medlogserver.db._session import get_async_session_context
from medlogserver.model import MedLogBaseModel
from medlogserver.db._base_crud import CRUDBase
from medlogserver.db.event import EventCRUD
from medlogserver.db.intake import IntakeCRUD
from medlogserver.db.interview import InterviewCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.db.study_permission import StudyPermissonCRUD
from medlogserver.db.user import UserCRUD
from medlogserver.db.user_auth import UserAuthCRUD
from medlogserver.db.worker_job import WorkerJobCRUD

from medlogserver.model.worker_job import WorkerJobCreate, WorkerJob, WorkerJobState
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.worker.tasks import Tasks

from medlogserver.db.drug_data.drug_dataset_version import (
    DrugDataSetVersionCRUD,
    DrugDataSetVersion,
)
from medlogserver.api.paginator import QueryParamsInterface, create_query_params_class

log = get_logger(modulename="Task:DrugDataLoader")
config = Config()


class DrugDataLoader:
    def __init__(self):
        from medlogserver.db.drug_data.importers import DRUG_IMPORTERS

        self.importer_class: Type[DrugDataSetImporterBase] = DRUG_IMPORTERS[
            config.DRUG_IMPORTER_PLUGIN
        ]
        self.importer = self.importer_class()

    async def _create_inital_drugdataset_entry_if_needed(self):
        if not config.DRUG_TABLE_PROVISIONING_SOURCE_DIR or (
            config.DRUG_IMPORTER_PLUGIN != "DummyDrugImporterV1"
            and config.DRUG_TABLE_PROVISIONING_SOURCE_DIR
            == Config.model_fields["DRUG_TABLE_PROVISIONING_SOURCE_DIR"].default
        ):
            # the user never set a local drug dataset to load and we are not using the dummydrug dataset
            return

        async with get_async_session_context() as session:
            async with DrugDataSetVersionCRUD.crud_context(
                session
            ) as drugdataset_version_crud:
                drugdataset_count = await drugdataset_version_crud.count()
                log.debug(
                    f"Check if inital dataset needs to be created. count: {drugdataset_count}"
                )
                if drugdataset_count == 0:
                    self.importer.source_dir = Path(
                        config.DRUG_TABLE_PROVISIONING_SOURCE_DIR
                    )
                    self.importer.version = (
                        await self.importer.get_drug_dataset_version()
                    )
                    initial_dataset = (
                        await self.importer.generate_drug_data_set_definition()
                    )
                    initial_dataset.import_path = str(self.importer.source_dir)
                    await drugdataset_version_crud.create(initial_dataset)

    async def _get_next_queued_drug_data_set(self) -> DrugDataSetVersion | None:
        async with get_async_session_context() as session:
            async with DrugDataSetVersionCRUD.crud_context(
                session
            ) as drugdataset_version_crud:
                drugdataset_version_crud: DrugDataSetVersionCRUD = (
                    drugdataset_version_crud
                )
                DrugDataSetVersionQueryParams: Type[QueryParamsInterface] = (
                    create_query_params_class(DrugDataSetVersion)
                )

                queued_drug_data_sets = await drugdataset_version_crud.list(
                    filter_import_status="queued",
                    filter_is_custom_drug_collection=False,
                    pagination=DrugDataSetVersionQueryParams(
                        order_by="dataset_version", order_desc=True
                    ),
                )
                log.debug(
                    f"_get_next_queued_drug_data_set result. {queued_drug_data_sets}"
                )
                first_queued_drug_data_set = None
                if queued_drug_data_sets:
                    first_queued_drug_data_set = queued_drug_data_sets[0]
        return first_queued_drug_data_set

    async def _rebuild_drugsearch_index(self):
        from medlogserver.db.drug_data.drug_search._base import (
            MedLogDrugSearchEngineBase,
        )
        from medlogserver.db.drug_data.drug_search.search_module_generic_sql import (
            GenericSQLDrugSearchEngine,
        )
        from medlogserver.db.drug_data.drug_search import SEARCH_ENGINES

        log.info("Build drug search index if needed...")
        search_engine_class: Type[MedLogDrugSearchEngineBase] = SEARCH_ENGINES[
            config.DRUG_SEARCHENGINE_CLASS
        ]
        search_engine: GenericSQLDrugSearchEngine = search_engine_class()

        await search_engine.build_index()

    async def _superseded_by(self, drug_dataset: DrugDataSetVersion) -> str | None:
        """Why a queued version must not be imported, or None if it may be.

        A queued version that is not newer than the active one would replace a
        newer dataset with an older one, and a release that is already imported or
        being imported in another row must not be imported twice.
        """
        from medlogserver.model.drug_data.drug_dataset_version import (
            select_current_active_dataset_version,
        )
        from medlogserver.utils import is_version_higher

        async with get_async_session_context() as session:
            active = (
                await session.exec(
                    select_current_active_dataset_version(self.importer.dataset_name)
                )
            ).one_or_none()
        if active is not None and not is_version_higher(
            drug_dataset.dataset_version, active.dataset_version
        ):
            return f"version `{active.dataset_version}` is active"
        for other in await self.importer.get_already_imported_datasets():
            if (
                other.id != drug_dataset.id
                and other.dataset_version == drug_dataset.dataset_version
                and other.import_status in ("running", "done")
            ):
                return f"the same release is already {other.import_status} (id {other.id})"
        return None

    async def _mark_superseded(self, drug_dataset: DrugDataSetVersion, reason: str):
        log.warning(
            f"Skip queued drug dataset `{drug_dataset.dataset_source_name}` version "
            f"`{drug_dataset.dataset_version}` (id {drug_dataset.id}): {reason}."
        )
        drug_dataset.import_status = "failed"
        # import_start stays NULL: a superseded version is no import attempt
        drug_dataset.import_end_datetime_utc = get_now_datetime()
        drug_dataset.import_error = f"Superseded: {reason}."
        async with get_async_session_context() as session:
            session.add(drug_dataset)
            await session.commit()

    async def load_new_drug_data_if_available(self) -> bool:
        """Import the next queued drug dataset, if there is one.

        Returns True if a dataset was imported. A failed import raises.
        """
        await self._create_inital_drugdataset_entry_if_needed()
        dataset_imported = False
        while True:
            drug_dataset = await self._get_next_queued_drug_data_set()
            if drug_dataset is None:
                log.info("...no new drug data available.")
                break
            reason = await self._superseded_by(drug_dataset)
            if reason is not None:
                await self._mark_superseded(drug_dataset, reason)
                continue
            log.debug(f"Import drug dataset: {drug_dataset}")
            # Import into exactly this row. Working the version out again from the
            # directory name (which unzipping can change) could create a second row
            # and leave this one queued for good.
            self.importer.source_dir = Path(drug_dataset.import_path)
            self.importer.version = drug_dataset.dataset_version
            self.importer._ensured_dataset_version = drug_dataset
            dataset_imported = await self.importer.start_import_process()
            gc.collect()
            if dataset_imported:
                # Older downloads are not needed any more.
                await self.importer.prune_downloaded_releases()
            break
        # Always verify the search index is healthy, regardless of whether new data
        # was loaded. This ensures a stale/incomplete index (e.g. from a previous
        # container crash mid-build) is detected and rebuilt on every task run.
        await self._rebuild_drugsearch_index()
        return dataset_imported

    async def create_follow_up_job_drug_data_cleaning(
        self, user_id: uuid.UUID | None, parent_job_id: uuid.UUID
    ):
        data_loader_job = WorkerJobCreate(
            task_name=Tasks(Tasks.DRUG_DATA_CLEANING).name,
            task_params=None,
            tags=[
                "drug-loading",
                f"triggeredBy:drug-data-loader/version:{self.importer.version}",
                f"triggeredByJobID:{parent_job_id}",
                f"version:{self.importer.version}",
            ],
            user_id=user_id,
        )

        async with get_async_session_context() as session:
            async with WorkerJobCRUD.crud_context(session) as worker_job_crud:
                log.debug(f"Create Task DrugDataCleaning Job {data_loader_job}")
                systemdata_loader_job_job = await worker_job_crud.create(
                    data_loader_job
                )


    async def create_follow_up_job_export_schema_build(
        self, user_id: uuid.UUID | None, parent_job_id: uuid.UUID
    ):
        # The export schemas list the reference values of the new dataset (issue #387)
        from medlogserver.worker.tasks.export_schema_build import (
            create_export_schema_build_job,
        )

        await create_export_schema_build_job(
            user_id=user_id,
            tags=[
                "drug-loading",
                f"triggeredBy:drug-data-loader/version:{self.importer.version}",
                f"triggeredByJobID:{parent_job_id}",
                f"version:{self.importer.version}",
            ],
        )


class TaskDrugDataLoading(TaskBase):
    async def work(self, source_dir: str = None, index_only: bool = False):
        """Import the next queued drug dataset and (re)build the search index.

        Args:
            source_dir: Unused, kept so existing job parameters stay valid.
            index_only: Only rebuild the search index if it is not built from the
                active dataset version. Imports nothing and queues no follow-up jobs.
        """
        drug_data_loader = DrugDataLoader()
        if index_only:
            log.info("Rebuild the drug search index if needed...")
            await drug_data_loader._rebuild_drugsearch_index()
            return
        log.info("Load new drug data if available...")
        try:
            dataset_imported = await drug_data_loader.load_new_drug_data_if_available()
        except Exception:
            # A failed import leaves the rows it committed so far. The cleaning job
            # removes them (the version is marked failed). The import itself is
            # retried at the next worker start or automatic update run.
            await drug_data_loader.create_follow_up_job_drug_data_cleaning(
                self.job.user_id, self.job.id
            )
            raise
        await drug_data_loader.create_follow_up_job_drug_data_cleaning(
            self.job.user_id, self.job.id
        )
        if dataset_imported:
            await drug_data_loader.create_follow_up_job_export_schema_build(
                self.job.user_id, self.job.id
            )
