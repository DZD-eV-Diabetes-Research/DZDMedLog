from typing import List, Dict, Type, Callable, Optional, Tuple
import importlib
import uuid
from pathlib import Path, PurePath
from dataclasses import dataclass
import yaml
import traceback

# internal imports
from medlogserver.worker.task import TaskBase
import pydantic
import gc

from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.db.drug_data.importers._base import DrugDataSetImporterBase
from medlogserver.db.drug_data.importers._download_storage import (
    BrokenReleaseArchiveError,
)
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

from medlogserver.db.drug_data.drug_dataset_version import (
    DrugDataSetVersionCRUD,
    DrugDataSetVersion,
)
from medlogserver.model.worker_job import WorkerJobCreate, WorkerJob, WorkerJobState
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.worker.tasks import Tasks

from medlogserver.api.paginator import QueryParamsInterface, create_query_params_class

log = get_logger(modulename="Task:DrugDataDownloader")
config = Config()


class DrugDataUpdateDownloader:
    def __init__(self):
        from medlogserver.db.drug_data.importers import DRUG_IMPORTERS

        self.importer_class: Type[DrugDataSetImporterBase] = DRUG_IMPORTERS[
            config.DRUG_IMPORTER_PLUGIN
        ]
        self.importer: DrugDataSetImporterBase = self.importer_class()

    async def download_new_drug_data_update_if_available(
        self, version: str | None = None
    ) -> bool:
        """Download and register a new drug data release if there is one.

        Args:
            version: The release to download. When None, the remote source is
                asked for an update first. When given (the caller has already
                checked), that release is downloaded without asking again, unless
                it is already registered.

        Returns:
            True if a release was downloaded and registered as a queued dataset
            version, so a loader job should follow. False if there was nothing to
            do or the download did not deliver a release.
        """
        if version is None:
            log.info("[DRUG DATA DOWNLOADER]: Check for new updates of drug data...")
            version = await self.importer.check_for_remote_dataset_update_available()
            if version is None:
                log.info(
                    "[DRUG DATA DOWNLOADER]: No update for drug data available. Do nothing."
                )
                return False
        else:
            already_registered = await self._get_registered_dataset_version(version)
            if already_registered is not None:
                log.info(
                    f"[DRUG DATA DOWNLOADER]: Drug dataset version `{version}` is already "
                    f"registered (import status `{already_registered.import_status}`). Do nothing."
                )
                return False
        log.info(f"[DRUG DATA DOWNLOADER]: Download drug dataset update `{version}`...")
        try:
            downloaded_importer = await self.importer.download_remote_dataset_update(
                version=version
            )
        except BrokenReleaseArchiveError as error:
            await self._register_broken_release(version, error)
            raise
        if downloaded_importer is None:
            log.warning(
                f"[DRUG DATA DOWNLOADER]: Drug dataset update `{version}` could not be "
                "downloaded (the release is no longer listed or the source is not "
                "reachable). Do nothing; the next update check tries again."
            )
            return False
        self.importer = downloaded_importer
        log.debug(
            f"[DRUG DATA DOWNLOADER]: Drug dataset update downloaded to {self.importer.source_dir}."
        )
        drug_data_set = await self.importer._ensure_drug_dataset_version()
        log.debug(
            f"[DRUG DATA DOWNLOADER]: New drug dataset downloaded and registered. drug_data_set: {drug_data_set}"
        )
        log.info(
            "[DRUG DATA DOWNLOADER]: New drug dataset downloaded and registered. Waiting for ingesting worker..."
        )
        # The new release is queued now, so it is protected. Older downloads go.
        await self.importer.prune_downloaded_releases()
        return True

    async def _register_broken_release(
        self, version: str, error: BrokenReleaseArchiveError
    ) -> DrugDataSetVersion:
        """Record a release whose archive can not be extracted as a failed attempt.

        Without a dataset version row the update check would offer the release at
        every run, and every run would download several GB again until the source
        replaces the archive. The row counts as a started import attempt, so
        DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS ends this, and a manual update can still
        try again. It holds no drug data, so it is marked as cleaned.
        """
        now = get_now_datetime()
        row = DrugDataSetVersion(
            dataset_version=version,
            dataset_source_name=self.importer.dataset_name,
            dataset_link=self.importer.dataset_link,
            is_custom_drugs_collection=False,
            current_active=None,
            import_path=None,
            import_status="failed",
            import_start_datetime_utc=now,
            import_end_datetime_utc=now,
            import_error=str(error),
            cleaned_date_datetime_utc=now,
        )
        async with get_async_session_context() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
        log.error(
            f"[DRUG DATA DOWNLOADER]: {error} Recorded as a failed import attempt of "
            f"release `{version}`."
        )
        return row

    async def _get_registered_dataset_version(
        self, version: str
    ) -> DrugDataSetVersion | None:
        """Return a dataset version row of this importer for `version` that is not
        failed, or None. A failed row does not count: its release may be fetched again.
        """
        for dataset_version in await self.importer.get_already_imported_datasets():
            if (
                dataset_version.dataset_version == version
                and dataset_version.import_status != "failed"
            ):
                return dataset_version
        return None

    async def create_follow_up_job_drug_data_loader(
        self, user_id: uuid.UUID | None, parent_job_id: uuid.UUID
    ):
        data_loader_job = WorkerJobCreate(
            task_name=Tasks(Tasks.DRUG_DATA_LOAD).name,
            task_params=None,
            tags=[
                "drug-loading",
                f"triggeredBy:drug-data-downloader/version:{self.importer.version}",
                f"triggeredByJobID:{parent_job_id}",
                f"version:{self.importer.version}",
            ],
            user_id=user_id,
        )

        async with get_async_session_context() as session:
            async with WorkerJobCRUD.crud_context(session) as worker_job_crud:
                log.debug(f"Create inital TaskDrugDataLoading Job {data_loader_job}")
                systemdata_loader_job_job = await worker_job_crud.create(
                    data_loader_job
                )


class TaskDrugDataUpdateDownload(TaskBase):
    async def work(self, source_dir: str = None, version: str | None = None):
        """Download a new drug data release and queue the loader job for it.

        Args:
            source_dir: Unused, kept so existing job parameters stay valid.
            version: The release to download (from the job's task_params). When
                not set, the remote source is checked for an update first.
        """
        log.info("Load new drug data if available...")
        drug_data_loader = DrugDataUpdateDownloader()
        downloaded = await drug_data_loader.download_new_drug_data_update_if_available(
            version=version
        )
        if not downloaded:
            log.info("No new drug data release downloaded. No loader job queued.")
            return
        await drug_data_loader.create_follow_up_job_drug_data_loader(
            self.job.user_id, self.job.id
        )
