from typing import List, Callable, Awaitable, Optional, Type
import datetime
import traceback
import pathlib
from medlogserver.db._session import get_async_session_context
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.model.worker_job import (
    WorkerJob,
    WorkerJobCreate,
    WorkerJobUpdate,
    WorkerJobState,
)
from medlogserver.worker.tasks import Tasks, import_task_class
from medlogserver.worker.task import TaskBase
from medlogserver.config import Config
from medlogserver.log import get_logger

log = get_logger(modulename="Task:AdHocJobRunner")
config = Config()


def drug_data_load_window_exemption(
    job: WorkerJob, has_active_dataset: bool
) -> Optional[str]:
    """Why a drug data load job may run outside DRUG_DATA_IMPORT_ALLOWED_HOURS.

    Returns a short reason, or None if the job has to wait for the allowed hours.
    """
    if (job.task_params or {}).get("index_only"):
        # A search index rebuild imports nothing. Holding it back would keep the
        # drug search unavailable until the allowed hours.
        return "it only rebuilds the drug search index"
    if job.user_id is not None:
        # Started by an administrator (PUT /drug/db/update); the download job
        # hands its user on to the load job.
        return "it was started by a user"
    if not has_active_dataset:
        # The first import: there is no drug data to protect and the search is
        # empty until the import is done.
        return "there is no imported drug data yet"
    return None


def drug_data_load_must_wait(
    job: WorkerJob,
    cfg: Config,
    now: datetime.datetime,
    has_active_dataset: bool,
) -> bool:
    """True if a queued job has to wait for DRUG_DATA_IMPORT_ALLOWED_HOURS.

    Only drug data load jobs wait, and only outside the allowed hours. A search
    index rebuild, a manual update and the first import never wait.
    """
    if job.task_name != Tasks.DRUG_DATA_LOAD.name:
        return False
    if cfg.drug_data_import_allowed_at(now):
        return False
    return drug_data_load_window_exemption(job, has_active_dataset) is None


def order_queued_jobs(jobs: List[WorkerJob]) -> List[WorkerJob]:
    """The order in which one runner tick runs its queued jobs.

    Jobs run one after another, and the database returns them in no defined order.
    A drug search index rebuild goes first: it takes far less time than an import
    or a download, and while the index is not built from the active dataset the
    drug search is unavailable. After a worker restart the recovery can queue a
    retry of an interrupted import next to such a rebuild; run in the other order,
    the search would stay unavailable for the whole import. All other jobs keep
    their order.
    """

    def is_index_rebuild(job: WorkerJob) -> bool:
        return job.task_name == Tasks.DRUG_DATA_LOAD.name and bool(
            (job.task_params or {}).get("index_only")
        )

    return sorted(jobs, key=lambda job: not is_index_rebuild(job))


async def _has_active_drug_dataset() -> bool:
    from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD

    async with get_async_session_context() as session:
        async with DrugDataSetVersionCRUD.crud_context(session) as version_crud:
            return await version_crud.get_current_active() is not None


class WorkerAdHocJobRunner:
    def __init__(
        self, delete_finished_jobs_after_n_minutes: Optional[int] = 60 * 24 * 7
    ):
        self.delete_finished_jobs_after_n_minutes = delete_finished_jobs_after_n_minutes

    async def run(self) -> List[WorkerJob]:
        """Pick up all queued jobs and run them once.
        This is not a re-running loop. It must be called in an intervall.

        Returns:
            List[WorkerJob]: All finished (Succeeded and Failed) jobs.
        """
        # log.debug("Start background adhoc job runner...")
        try:
            queued_jobs = await self._pick_up_queued_jobs()
            finished_jobs = await self._process_jobs(queued_jobs)
            await self._tidy_up_old_jobs()
            # log.debug("...finished background adhoc job runner.")
            if finished_jobs:
                return f"Jobs that did run {finished_jobs}"
            else:
                return None
        except Exception as error:
            # Lost some error raises. lets log explicit. To be investigated what happend here...
            log.error(error, exc_info=True)
            raise error

    async def _get_jobs(
        self, filter_job_state: Optional[WorkerJobState]
    ) -> List[WorkerJob]:
        jobs: List[WorkerJob] = []
        async with get_async_session_context() as session:
            async with WorkerJobCRUD.crud_context(session) as worker_job_crud:
                worker_job_crud: WorkerJobCRUD = worker_job_crud
                jobs = list(
                    await worker_job_crud.list(
                        filter_job_state=filter_job_state, filter_intervalled_job=False
                    )
                )
        return jobs

    async def _pick_up_queued_jobs(self) -> List[WorkerJob]:
        return order_queued_jobs(
            await self._get_jobs(filter_job_state=WorkerJobState.QUEUED)
        )

    async def _process_jobs(self, jobs: List[WorkerJob]) -> List[WorkerJob]:
        finished_jobs: List[WorkerJob] = []
        now = datetime.datetime.now(tz=datetime.UTC)
        for job in jobs:
            if job.task_name == Tasks.DRUG_DATA_LOAD.name and not (
                config.drug_data_import_allowed_at(now)
            ):
                # The database is only asked when no other exemption applies. Not
                # cached: a load job that ran earlier in this loop may have imported
                # the first dataset.
                has_active_dataset = True
                if drug_data_load_window_exemption(job, has_active_dataset) is None:
                    has_active_dataset = await _has_active_drug_dataset()
                if drug_data_load_must_wait(job, config, now, has_active_dataset):
                    log.info(
                        f"Deferring {job.task_name} job (id={job.id}): current hour {now.hour} UTC "
                        f"is not in DRUG_DATA_IMPORT_ALLOWED_HOURS={config.DRUG_DATA_IMPORT_ALLOWED_HOURS}. "
                        "Job remains queued."
                    )
                    continue
                log.info(
                    f"Run {job.task_name} job (id={job.id}) outside DRUG_DATA_IMPORT_ALLOWED_HOURS="
                    f"{config.DRUG_DATA_IMPORT_ALLOWED_HOURS}, because "
                    f"{drug_data_load_window_exemption(job, has_active_dataset)}."
                )
            # Type[TaskBase]
            log.info(f"Run adhoc job {job.task_name}...")
            job_task_class = import_task_class(Tasks[job.task_name].value)
            job_task = job_task_class(job=job, task_params=job.task_params)
            await job_task.job_start()
            log.info(f"Adhoc Job {job.task_name} done.")
        return finished_jobs

    async def _tidy_up_old_jobs(self):
        if self.delete_finished_jobs_after_n_minutes:
            max_age_sec = self.delete_finished_jobs_after_n_minutes * 60
            failed_jobs = await self._get_jobs(filter_job_state=WorkerJobState.FAILED)
            succeeded_jobs = await self._get_jobs(
                filter_job_state=WorkerJobState.SUCCESS
            )
            for job in failed_jobs + succeeded_jobs:
                # HOTFIX: sqlite doesnot support timezone aware dates(?)
                if job.run_finished_at.tzinfo is None:
                    job.run_finished_at = job.run_finished_at.replace(
                        tzinfo=datetime.UTC
                    )
                job_age: datetime.timedelta = (
                    datetime.datetime.now(tz=datetime.UTC) - job.run_finished_at
                )
                if job_age.total_seconds() > max_age_sec:
                    log.debug(f"Remove obsolete job {job!r}")
                    job_task_class = import_task_class(Tasks[job.task_name].value)
                    await job_task_class(
                        job=job, task_params=job.task_params
                    ).clean_up()
                    await self._delete_job(job)

    async def _delete_job(self, job: WorkerJob):
        async with get_async_session_context() as session:
            async with WorkerJobCRUD.crud_context(session) as worker_job_crud:
                crud: WorkerJobCRUD = worker_job_crud
                await crud.delete(job.id)


class TaskRunAdHocJobs(TaskBase):
    async def work(self):
        runner = WorkerAdHocJobRunner(
            delete_finished_jobs_after_n_minutes=config.BACKGROUND_WORKER_TIDY_UP_FINISHED_JOBS_AFTER_N_MIN
        )
        return await runner.run()
