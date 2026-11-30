from typing import List, Dict, Type, Callable, Optional, Tuple
import datetime
import importlib
import uuid
from pathlib import Path, PurePath
from dataclasses import dataclass
import yaml
import traceback

# internal imports
from medlogserver.worker.task import TaskBase

from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.db._session import get_async_session_context
from medlogserver.db.drug_data.importers._base import DrugDataSetImporterBase
from medlogserver.db.drug_data.drug_update_handler.drug_updater_handler import (
    DrugUpdateHandler,
)

from medlogserver.model.worker_job import WorkerJobCreate, WorkerJob, WorkerJobState
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.worker.tasks import Tasks

from medlogserver.db.drug_data.drug_dataset_version import (
    DrugDataSetVersionCRUD,
    DrugDataSetVersion,
)
from medlogserver.api.paginator import QueryParamsInterface, create_query_params_class

log = get_logger(modulename="Task:DrugDataAutoUpdater")
config = Config()


class DrugDataAutoUpdater:
    async def trigger_update(self, parent_job_id: uuid.UUID):
        drug_update_handler = DrugUpdateHandler(user_id=None)
        async with get_async_session_context() as session:
            async with (
                DrugDataSetVersionCRUD.crud_context(
                    session
                ) as drug_dataset_version_crud,
                WorkerJobCRUD.crud_context(session) as worker_job_crud,
            ):
                try:
                    return await drug_update_handler.trigger_drug_update_active(
                        drug_dataset_version_crud=drug_dataset_version_crud,
                        worker_job_crud=worker_job_crud,
                        parent_job_id=parent_job_id,
                    )
                except NotImplementedError:
                    log.error(
                        f"Auto updating is enabled but the current drug importer `{config.DRUG_IMPORTER_PLUGIN}` module does not support auto updating."
                    )


class TaskDrugDataAutoUpdater(TaskBase):
    async def work(self):
        if not config.DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB:
            log.info(
                f"Skip drug database auto update because `config.DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB`:{config.DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB}"
            )
            return
        now = datetime.datetime.now(datetime.timezone.utc)
        if not config.drug_data_import_allowed_at(now):
            # The worker schedules this task within the allowed hours. This guard
            # covers a run that starts late (after a blocking job) and any other caller.
            log.info(
                f"Skip drug database auto update: current hour {now.hour} UTC is outside "
                f"DRUG_DATA_IMPORT_ALLOWED_HOURS={config.DRUG_DATA_IMPORT_ALLOWED_HOURS}."
            )
            return "skipped: outside DRUG_DATA_IMPORT_ALLOWED_HOURS"
        log.info("Start checking if new drug update is available...")
        await self._schedule_import_retries()
        drug_auto_uploader = DrugDataAutoUpdater()

        await drug_auto_uploader.trigger_update(parent_job_id=self.job.id)

    async def _schedule_import_retries(self):
        """Retry a failed drug import from its local files, if they are complete.

        Runs before the update check: a retry that is queued here blocks its release
        in the check, so it is not downloaded again. Without complete files the check
        offers the release again and it is downloaded.
        """
        from medlogserver.db.drug_data.drug_import_recovery import DrugImportRecovery

        try:
            await DrugImportRecovery().schedule_retries()
        except Exception:
            log.exception("Scheduling a retry of a failed drug data import failed.")
