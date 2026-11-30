from typing import Dict, List, AsyncIterator, Literal, Optional, Self, Type
from dataclasses import dataclass
import datetime
import uuid

from fastapi import Response, status
from medlogserver.db._session import get_async_session_context
from sqlmodel.ext.asyncio.session import AsyncSession
from medlogserver.model.worker_job import (
    WorkerJob,
    WorkerJobCreate,
    WorkerJobState,
)
from medlogserver.db.worker_job import WorkerJobCRUD, Tasks
from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD
from medlogserver.model.drug_data.drug_dataset_version import DrugDataSetVersion
from medlogserver.model.drug_updater_status import DrugUpdaterStatus
from medlogserver.db.drug_data.importers import DRUG_IMPORTERS
from medlogserver.db.drug_data.importers._base import (
    last_worked_on,
    newer_releases_not_failed,
)
from medlogserver.utils import highest_version, is_version_higher


from medlogserver.log import get_logger
from medlogserver.config import Config

log = get_logger(modulename="DRUG_UPDATE_HANDLER")
config = Config()
DRUG_IMPORTER_CLASS = DRUG_IMPORTERS[config.DRUG_IMPORTER_PLUGIN]


@dataclass
class UpdateInProgress:
    """A drug data update that is in progress, see `_get_update_in_progress()`."""

    # the dataset version being updated to, None if not known
    version: Optional[str]
    # True while the release is downloaded, before its import
    is_download: bool = False


def _job_dataset_version(job: WorkerJob) -> Optional[str]:
    """The dataset version a download job fetches, None if the job does not say."""
    version = (job.task_params or {}).get("version")
    if version:
        return version
    return next(
        (tag.removeprefix("version:") for tag in job.tags if tag.startswith("version:")),
        None,
    )


class DrugUpdateHandler:
    def __init__(
        self,
        user_id: Optional[uuid.UUID] = None,
    ):
        self.user_id = user_id

    async def get_drug_update_status(
        self,
        drug_dataset_version_crud: DrugDataSetVersionCRUD,
        worker_job_crud: WorkerJobCRUD,
    ) -> DrugUpdaterStatus:
        return await self._get_drug_update_status(
            drug_dataset_version_crud, worker_job_crud
        )

    async def trigger_drug_update_active(
        self,
        drug_dataset_version_crud: DrugDataSetVersionCRUD,
        worker_job_crud: WorkerJobCRUD,
        http_response: Optional[Response] = None,
        parent_job_id: Optional[uuid.UUID] = None,
        extra_job_tags: Optional[List[str]] = None,
        ignore_attempt_limit: bool = False,
    ) -> DrugUpdaterStatus:
        """Queue the download of an available drug data update.

        Args:
            ignore_attempt_limit: Also offer a release whose import already failed
                `DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS` times. Only a manual update by an
                administrator sets this; the automatic update keeps the limit.
        """
        updater_status = await self._get_drug_update_status(
            drug_dataset_version_crud,
            worker_job_crud,
            ignore_attempt_limit=ignore_attempt_limit,
        )
        if updater_status.update_available:
            tags = [
                "drug-data-download",
                f"version:{updater_status.update_available_version}",
            ]
            if parent_job_id:
                tags.extend(
                    [
                        f"triggeredBy:drug-data-auto-updater/version:{updater_status.update_available_version}",
                        f"triggeredByJobID:{parent_job_id}",
                    ]
                )
            if extra_job_tags:
                tags.extend(extra_job_tags)
            data_download_job = WorkerJobCreate(
                task_name=Tasks(Tasks.DRUG_DATA_UPDATE_DOWNLOAD).name,
                # The download fetches exactly the release checked here and does not
                # run the update check again (which would apply the attempt limit
                # a manual update ignores).
                task_params={"version": updater_status.update_available_version},
                tags=tags,
                user_id=self.user_id,
            )
            data_download_job = await worker_job_crud.create(data_download_job)
            if http_response:
                http_response.status_code = status.HTTP_201_CREATED
        elif self.user_id is not None:
            # A release that is already downloaded (or queued for a retry by the
            # recovery) blocks a new download. Its load job may wait for
            # DRUG_DATA_IMPORT_ALLOWED_HOURS; a manual update starts it right away.
            if await self._start_waiting_imports_now(worker_job_crud) and http_response:
                http_response.status_code = status.HTTP_201_CREATED
        return await self._get_drug_update_status(
            drug_dataset_version_crud,
            worker_job_crud,
            ignore_attempt_limit=ignore_attempt_limit,
        )

    async def _start_waiting_imports_now(self, worker_job_crud: WorkerJobCRUD) -> bool:
        """Hand the queued drug data load jobs that no user started to this user.

        The job runner holds back a load job outside DRUG_DATA_IMPORT_ALLOWED_HOURS
        unless a user started it, so the job starts at the next runner tick.

        Returns:
            True if a job was handed over.
        """
        waiting_jobs = [
            job
            for job in await worker_job_crud.list(
                filter_task=Tasks.DRUG_DATA_LOAD,
                filter_job_state=WorkerJobState.QUEUED,
            )
            if job.user_id is None and not (job.task_params or {}).get("index_only")
        ]
        for job in waiting_jobs:
            log.info(
                f"Drug data load job (id={job.id}, tags {job.tags}) is started by a manual "
                f"update of user {self.user_id} and no longer waits for "
                "DRUG_DATA_IMPORT_ALLOWED_HOURS."
            )
            job.user_id = self.user_id
            worker_job_crud.session.add(job)
        if waiting_jobs:
            await worker_job_crud.session.commit()
        return bool(waiting_jobs)

    async def _get_drug_loading_worker_jobs(
        self,
        worker_job_crud: WorkerJobCRUD,
        filter_drug_dataset_version_str: str | None = None,
        filter_failed_jobs: bool | None = None,
    ) -> List[WorkerJob]:
        download_jobs_queued: List[WorkerJob] = []
        download_jobs_running: List[WorkerJob] = []
        download_jobs_failed: List[WorkerJob] = []

        loading_jobs_queued: List[WorkerJob] = []
        loading_jobs_running: List[WorkerJob] = []
        loading_jobs_failed: List[WorkerJob] = []
        log.debug(
            f"_get_drug_loading_worker_jobs filter_drug_dataset_version_str {filter_drug_dataset_version_str}"
        )
        if filter_failed_jobs != True:
            download_jobs_queued = await worker_job_crud.list(
                filter_task=Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
                filter_job_state=WorkerJobState.QUEUED,
                filter_tags=[
                    f"version:{filter_drug_dataset_version_str}",
                ]
                if filter_drug_dataset_version_str
                else None,
            )

            download_jobs_running = list(
                await worker_job_crud.list(
                    filter_task=Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
                    filter_job_state=WorkerJobState.RUNNING,
                    filter_tags=[
                        f"version:{filter_drug_dataset_version_str}",
                    ]
                    if filter_drug_dataset_version_str
                    else None,
                )
            )
            loading_jobs_queued = list(
                await worker_job_crud.list(
                    filter_task=Tasks.DRUG_DATA_LOAD,
                    filter_job_state=WorkerJobState.QUEUED,
                    filter_tags=[
                        f"version:{filter_drug_dataset_version_str}",
                    ]
                    if filter_drug_dataset_version_str
                    else None,
                )
            )
            loading_jobs_running = list(
                await worker_job_crud.list(
                    filter_task=Tasks.DRUG_DATA_LOAD,
                    filter_job_state=WorkerJobState.RUNNING,
                    filter_tags=[
                        f"version:{filter_drug_dataset_version_str}",
                    ]
                    if filter_drug_dataset_version_str
                    else None,
                )
            )

        if filter_failed_jobs != False:
            download_jobs_failed = list(
                await worker_job_crud.list(
                    filter_task=Tasks.DRUG_DATA_UPDATE_DOWNLOAD,
                    filter_job_state=WorkerJobState.FAILED,
                    filter_tags=[
                        f"version:{filter_drug_dataset_version_str}",
                    ]
                    if filter_drug_dataset_version_str
                    else None,
                )
            )

            loading_jobs_failed = list(
                await worker_job_crud.list(
                    filter_task=Tasks.DRUG_DATA_LOAD,
                    filter_job_state=WorkerJobState.FAILED,
                    filter_tags=[
                        f"version:{filter_drug_dataset_version_str}",
                    ]
                    if filter_drug_dataset_version_str
                    else None,
                )
            )
            # Exclude jobs that were closed by external events (worker restart or
            # migration cleanup) — these are not real failures and should not
            # bubble up as errors in the status response.
            _INTERRUPTED_TAGS = {"closedByWorkerRestart", "closedByMigration"}
            download_jobs_failed = [
                j for j in download_jobs_failed
                if not _INTERRUPTED_TAGS.intersection(j.tags)
            ]
            loading_jobs_failed = [
                j for j in loading_jobs_failed
                if not _INTERRUPTED_TAGS.intersection(j.tags)
            ]

        return (
            download_jobs_queued
            + download_jobs_running
            + download_jobs_failed
            + loading_jobs_queued
            + loading_jobs_running
            + loading_jobs_failed
        )

    async def _get_update_in_progress(
        self,
        drug_dataset_version_crud: DrugDataSetVersionCRUD,
        worker_job_crud: WorkerJobCRUD,
        current_drug_dataset: Optional[DrugDataSetVersion],
        now: Optional[datetime.datetime] = None,
    ) -> Optional[UpdateInProgress]:
        """The drug data update that is in progress right now, None if there is none.

        An update is in progress while
        - a dataset version is being imported (import status `running`),
        - a download job runs or is queued (the job runner never holds one back),
        - a load job runs or is about to run (queued and not held back by
          DRUG_DATA_IMPORT_ALLOWED_HOURS) and there is a queued dataset version
          for it to import.

        A load job that waits for the allowed hours, a search index rebuild and a
        load job with nothing to import (for example the job that MedLog queues at
        its start) are no update in progress.
        """
        from medlogserver.worker.tasks.run_ad_hoc_jobs import drug_data_load_must_wait

        running_versions = await drug_dataset_version_crud.list(
            filter_import_status="running", filter_is_custom_drug_collection=False
        )
        if running_versions:
            return UpdateInProgress(
                version=highest_version([v.dataset_version for v in running_versions])
            )

        for state in (WorkerJobState.RUNNING, WorkerJobState.QUEUED):
            download_jobs = await worker_job_crud.list(
                filter_task=Tasks.DRUG_DATA_UPDATE_DOWNLOAD, filter_job_state=state
            )
            if download_jobs:
                return UpdateInProgress(
                    version=_job_dataset_version(download_jobs[0]), is_download=True
                )

        queued_versions = [
            v.dataset_version
            for v in await drug_dataset_version_crud.list(
                filter_import_status="queued", filter_is_custom_drug_collection=False
            )
            # The loader skips a queued version that is not newer than the active one.
            if current_drug_dataset is None
            or is_version_higher(v.dataset_version, current_drug_dataset.dataset_version)
        ]
        if not queued_versions:
            return None
        if now is None:
            now = datetime.datetime.now(tz=datetime.UTC)
        has_active_dataset = current_drug_dataset is not None
        for state in (WorkerJobState.RUNNING, WorkerJobState.QUEUED):
            for job in await worker_job_crud.list(
                filter_task=Tasks.DRUG_DATA_LOAD, filter_job_state=state
            ):
                if (job.task_params or {}).get("index_only"):
                    continue
                if state == WorkerJobState.QUEUED and drug_data_load_must_wait(
                    job, config, now, has_active_dataset
                ):
                    continue
                # The loader imports the highest queued version first.
                return UpdateInProgress(version=highest_version(queued_versions))
        return None

    async def _is_download_active(
        self, worker_job_crud: WorkerJobCRUD, version: str
    ) -> bool:
        """True if a queued or running download job fetches `version`.

        A download job that does not name its release fetches the available update,
        so it counts for every version.
        """
        for state in (WorkerJobState.RUNNING, WorkerJobState.QUEUED):
            for job in await worker_job_crud.list(
                filter_task=Tasks.DRUG_DATA_UPDATE_DOWNLOAD, filter_job_state=state
            ):
                if _job_dataset_version(job) in (None, version):
                    return True
        return False

    async def _get_last_finished_dataset(
        self, drug_dataset_version_crud: DrugDataSetVersionCRUD
    ) -> Optional[DrugDataSetVersion]:
        """The newest dataset version whose import has ended, None if there is none.

        A version that is queued or being imported has no end time yet. It must not
        hide when the previous update ended.
        """
        finished = [
            row
            for row in await drug_dataset_version_crud.list(
                filter_is_custom_drug_collection=False
            )
            if row.import_end_datetime_utc is not None
        ]
        if not finished:
            return None
        newest_version = highest_version([row.dataset_version for row in finished])
        # A release can have several rows (failed attempts and the one that worked).
        # SQLite returns naive, PostgreSQL aware timestamps, all of them UTC.
        return max(
            (row for row in finished if row.dataset_version == newest_version),
            key=lambda row: row.import_end_datetime_utc.replace(tzinfo=None),
        )

    async def _get_failed_import_error(
        self,
        current_drug_dataset: Optional[DrugDataSetVersion],
        worker_job_crud: WorkerJobCRUD,
        available_update_version: Optional[str],
    ) -> str | None:
        """The error of the newest release that is newer than the active one and
        whose imports all failed, None if there is no such release or if an update
        follows without an administrator stepping in.

        An interrupted import ends without a failed job (the worker closes it at its
        next start), so without this the status would not show it at all.

        The failure is no error for the users (the status shows the update in
        progress or nothing) while
        - a newer release is queued or being imported (the retry gives up the
          failed release for it, see `release_waiting_for_retry()`),
        - the failed release is being downloaded again (also by a manual update),
        - the automatic update will download a newer release,
        - an automatic retry of the failed release is pending (waiting for
          DRUG_DATA_IMPORT_ALLOWED_HOURS, for its download or for its import).
        It is reported once none of that follows: the attempts are used up, or the
        files are gone and the release can not be downloaded again automatically.

        Args:
            worker_job_crud: To find a download of the failed release.
            available_update_version: The update the update check offers.
        """
        importer = DRUG_IMPORTER_CLASS()
        rows = await importer.get_already_imported_datasets()
        not_failed_versions = {
            r.dataset_version for r in rows if r.import_status != "failed"
        }
        failed_rows = [
            r
            for r in rows
            if r.import_status == "failed"
            and r.import_error
            and r.dataset_version not in not_failed_versions
            and (
                current_drug_dataset is None
                or is_version_higher(
                    r.dataset_version, current_drug_dataset.dataset_version
                )
            )
        ]
        if not failed_rows:
            return None
        newest_version = highest_version([r.dataset_version for r in failed_rows])
        if newer_releases_not_failed(rows, newest_version):
            return None
        if await self._is_download_active(worker_job_crud, newest_version):
            return None
        if (
            available_update_version
            and is_version_higher(available_update_version, newest_version)
            and importer.updates_automatically()
        ):
            return None
        if await importer.automatic_import_retry_follows(newest_version, rows):
            return None
        newest_rows = [r for r in failed_rows if r.dataset_version == newest_version]
        return max(newest_rows, key=last_worked_on).import_error

    async def _get_drug_update_status(
        self,
        drug_dataset_version_crud: DrugDataSetVersionCRUD,
        worker_job_crud: WorkerJobCRUD,
        ignore_attempt_limit: bool = False,
    ) -> DrugUpdaterStatus:
        # Obtain System Data
        current_drug_dataset = await drug_dataset_version_crud.get_current_active()
        last_finished_drug_dataset = await self._get_last_finished_dataset(
            drug_dataset_version_crud
        )

        # The status (GET) keeps the attempt limit, otherwise a release that keeps
        # failing would show as an available update for good.
        importer = DRUG_IMPORTER_CLASS()
        available_update_version = (
            await importer.check_for_remote_dataset_update_available(
                ignore_attempt_limit=ignore_attempt_limit
            )
        )

        # get_current_active() only returns a finished, activated version. During an
        # update it stays at the previous version until the new one is complete.
        current_drug_data_ready_to_use = current_drug_dataset is not None

        # generate DrugUpdaterStatus

        update_running_version: str | None = None
        update_in_progress = await self._get_update_in_progress(
            drug_dataset_version_crud,
            worker_job_crud,
            current_drug_dataset=current_drug_dataset,
        )
        update_running = update_in_progress is not None
        if update_in_progress is not None:
            update_running_version = update_in_progress.version
            if update_running_version is None and update_in_progress.is_download:
                # A download job without a release fetches the available update.
                update_running_version = available_update_version
        failed_loading_jobs: List[WorkerJob] = await self._get_drug_loading_worker_jobs(
            worker_job_crud,
            filter_drug_dataset_version_str=available_update_version,
            filter_failed_jobs=True,
        )
        last_error: str | None = None
        if failed_loading_jobs:
            last_error = failed_loading_jobs[0].last_error
        if last_error is None:
            last_error = await self._get_failed_import_error(
                current_drug_dataset, worker_job_crud, available_update_version
            )

        log.debug(
            f"_get_drug_update_status update_in_progress: {update_in_progress}, "
            f"available_update_version: {available_update_version}"
        )

        if available_update_version and (
            (update_running and update_running_version == available_update_version)
            or await self._is_download_active(worker_job_crud, available_update_version)
        ):
            # Do not offer the release that is being updated to or downloaded, so it
            # is not started a second time. The reported update can be the import
            # of an older release while a download of this one waits in the queue.
            available_update_version = None
        update_available = True if available_update_version else False

        return DrugUpdaterStatus(
            update_available=update_available,
            update_available_version=available_update_version,
            update_running=update_running,
            update_running_version=update_running_version if update_running else None,
            last_update_run_datetime_utc=last_finished_drug_dataset.import_end_datetime_utc
            if last_finished_drug_dataset
            else None,
            last_update_run_error=last_error,
            current_drug_data_version=current_drug_dataset.dataset_version
            if current_drug_dataset
            else None,
            current_drug_data_ready_to_use=current_drug_data_ready_to_use,
        )
