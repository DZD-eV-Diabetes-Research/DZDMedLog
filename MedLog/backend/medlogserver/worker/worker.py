from typing import Any, List, Optional, Dict, Tuple
from pathlib import Path, PurePath
import asyncio
import datetime
import multiprocessing

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from apscheduler.executors.asyncio import AsyncIOExecutor
from sqlalchemy import text, ScalarResult
from sqlalchemy.exc import SQLAlchemyError

from medlogserver.db._session import get_async_session_context
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.model.worker_job import WorkerJob, WorkerJobUpdate, WorkerJobState
from medlogserver.worker.tasks import Tasks, import_task_class
from medlogserver.worker.task import task_runner

from medlogserver.utils import get_default_file_data, get_now_datetime
from medlogserver.run_db_migrations import (
    get_db_migration_heads,
    get_known_db_migration_revisions,
)
from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.log import _log_queue


def _worker_init(q):
    import medlogserver.log as log_module

    log_module._log_queue = q


log = get_logger(modulename="WORKER")
config = Config()


# How late a scheduled run of the drug data auto updater may start. The FTP download
# and the unzip of a drug data release block the worker's event loop for minutes; with
# APScheduler's default of one second, a run due in that time would be dropped and,
# with a short DRUG_DATA_IMPORT_ALLOWED_HOURS window, the whole night would be lost.
DRUG_UPDATE_MISFIRE_GRACE_TIME_SEC = 3600


def _build_trigger_for_job(
    b_job: WorkerJob, cfg: Config = config
) -> Tuple[BaseTrigger, Dict[str, Any]]:
    """The APScheduler trigger for an interval job, plus extra `add_job` arguments.

    The drug data auto updater follows DRUG_DATA_IMPORT_ALLOWED_HOURS when it is
    set: it runs at the start of each allowed hour (UTC) and not at worker start.
    The job's stored `interval_params` are ignored then. Every other job, and the
    auto updater without allowed hours, runs at worker start and then in its
    interval.
    """
    if (
        b_job.task_name == Tasks.DRUG_DATA_AUTO_UPDATER.name
        and cfg.DRUG_DATA_IMPORT_ALLOWED_HOURS is not None
    ):
        trigger = CronTrigger(
            hour=",".join(str(hour) for hour in cfg.DRUG_DATA_IMPORT_ALLOWED_HOURS),
            minute=0,
            timezone=datetime.timezone.utc,
        )
        # No `next_run_time` here: the first run follows the schedule. Passing
        # `next_run_time=None` instead would add the job paused, so it never runs.
        return trigger, {"misfire_grace_time": DRUG_UPDATE_MISFIRE_GRACE_TIME_SEC}
    # APScheduler's IntervalTrigger schedules the first run one full interval
    # into the future. For long intervals (e.g. the drug data auto-updater runs
    # every 1 day) that means a fresh instance would not poll the remote source
    # until a day after startup. Force an initial run at startup so interval jobs
    # execute once immediately and then continue on their interval.
    return IntervalTrigger(**b_job.interval_params), {
        "next_run_time": datetime.datetime.now()
    }


# How long the worker waits for the web server to finish the database migrations.
# Much longer than the wait for the job table: a migration that builds an index on
# a large drug database can take minutes, and in a deployment with a separate worker
# container the web server container may start later than the worker.
DB_MIGRATIONS_WAIT_TIMEOUT_SEC = 15 * 60


async def _get_db_schema_revisions() -> Optional[set]:
    """The revision(s) in `alembic_version`, None if the table does not exist yet."""
    try:
        async with get_async_session_context() as session:
            result = await session.execute(text("SELECT version_num FROM alembic_version"))
            return set(result.scalars().all())
    except SQLAlchemyError:
        return None


async def _wait_for_db_migrations_at_head(
    timeout_sec: float = DB_MIGRATIONS_WAIT_TIMEOUT_SEC,
    poll_interval_sec: float = 2.0,
    progress_log_interval_sec: float = 30.0,
) -> bool:
    """Wait until the database schema is at the migration head of this MedLog version.

    Only the web server runs the migrations (at its start). On an existing database
    the default worker jobs are already there, so without this wait a worker that
    starts at the same time as an updated web server would run its jobs against the
    old schema while the migrations are still running.

    Returns True once the schema is at head, False (with a warning) when the
    database is at a revision this MedLog version does not know (it was migrated by
    a newer version), since waiting can not help then. Raises TimeoutError when the
    schema does not reach head within `timeout_sec`.
    """
    expected = get_db_migration_heads()
    known = get_known_db_migration_revisions()
    loop = asyncio.get_event_loop()
    start_time = loop.time()
    last_progress_log = start_time
    log.info(
        f"Background worker waits for the database migrations to reach revision {sorted(expected)}..."
    )
    while True:
        current = await _get_db_schema_revisions()
        if current == expected:
            log.info(
                f"Database schema is at migration revision {sorted(current)}, which this worker expects."
            )
            return True
        if current and not current <= known:
            log.warning(
                f"Database schema is at migration revision {sorted(current)}, which this MedLog version "
                f"does not know (it expects {sorted(expected)}). The database was probably migrated by a "
                "newer MedLog version. Starting the worker anyway."
            )
            return False
        now = loop.time()
        if now - start_time >= timeout_sec:
            raise TimeoutError(
                f"Database schema did not reach migration revision {sorted(expected)} within {timeout_sec} seconds "
                f"(it is at {sorted(current) if current else 'no revision'}). The web server runs the database "
                "migrations at its start, check its log."
            )
        if now - last_progress_log >= progress_log_interval_sec:
            log.info(
                f"Background worker still waits for the database migrations: schema is at "
                f"{sorted(current) if current else 'no revision'}, expected {sorted(expected)}."
            )
            last_progress_log = now
        await asyncio.sleep(poll_interval_sec)


async def _wait_for_datascheme_healthy(timeout_sec=60):
    # on first time start the database may not be initialized yet. we need to wait to the `worker_job`-table to be created from the main process
    log.info("Backroundworker wait for job table to be created if neccessary...")

    start_time = asyncio.get_event_loop().time()
    # get count of default job that need to be in database
    default_data = get_default_file_data(config.APP_PROVISIONING_DEFAULT_DATA_YAML_FILE)

    default_data_items_WorkerJobCreate: Dict = [
        item
        for item in default_data["items"]
        if "medlogserver.model.worker_job.WorkerJobCreate" in item
    ][0]["medlogserver.model.worker_job.WorkerJobCreate"]
    log.debug(f"default_data_item_WorkerJobCreate {default_data_items_WorkerJobCreate}")
    # f*** this. created https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues/131

    default_jobs_count_awaited = len(default_data_items_WorkerJobCreate)
    log.debug(f"default_jobs_count_awaited {default_jobs_count_awaited}")

    while True:
        try:
            async with get_async_session_context() as session:
                # Database agnostic approach: try to query the table directly
                result: ScalarResult = await session.exec(
                    text("SELECT count(*) FROM worker_job")
                )
                job_count = result.one()[0]
                log.debug(f"job_count {job_count}")
                if job_count >= default_jobs_count_awaited:
                    log.info(
                        "Backroundworker found table worker_job default jobs deployed"
                    )
                    break
                log.debug(
                    "Backroundworker wait for default jobs in job table to be created..."
                )
        except SQLAlchemyError:
            # Table doesn't exist or other DB error - continue waiting
            pass

        # Check timeout
        if asyncio.get_event_loop().time() - start_time >= timeout_sec:
            raise TimeoutError(
                f"Database schema not ready within {timeout_sec} seconds"
            )

        await asyncio.sleep(1)

    await _wait_for_db_migrations_at_head()
    log.info("Background worker found the database schema healthy")
    return True


async def _fence_stale_running_jobs():
    """On worker startup, close any ad-hoc jobs stuck in RUNNING state.

    If the worker process was killed mid-job (e.g. container restart), one-shot
    ad-hoc jobs are left with run_started_at set but run_finished_at never written.
    They would stay RUNNING forever because nothing re-triggers them.

    Interval jobs are intentionally excluded: the scheduler overwrites run_started_at
    on every tick, so they recover on their own without intervention.
    """
    async with get_async_session_context() as session:
        async with WorkerJobCRUD.crud_context(session) as worker_job_crud:
            stale_jobs = await worker_job_crud.list(
                filter_job_state=WorkerJobState.RUNNING,
                filter_intervalled_job=False,
            )
            if not stale_jobs:
                return
            log.warning(
                f"Found {len(stale_jobs)} ad-hoc job(s) stuck in RUNNING state from a "
                "previous worker process. Closing them as FAILED."
            )
            for job in stale_jobs:
                job.tags = list(job.tags) + ["closedByWorkerRestart"]
                job.run_finished_at = get_now_datetime()
                job.last_error = (
                    "Job was interrupted before completion (worker process restarted)."
                )
                await worker_job_crud.update(job)


async def _recover_drug_imports():
    """Repair drug imports a stopped worker left behind (issue #411).

    Runs once per worker start, after the stale jobs are closed and before the
    scheduler runs any job. MedLog supports exactly one background worker: a drug
    import that is marked as running at this point can only be left over from a
    worker that stopped. An error here is logged and never keeps the worker from
    starting.
    """
    from medlogserver.db.drug_data.drug_import_recovery import DrugImportRecovery

    try:
        await DrugImportRecovery().recover_after_worker_start()
    except Exception:
        log.exception(
            "Recovery of interrupted or failed drug data imports failed. The worker "
            "starts anyway; the recovery runs again at the next worker start."
        )


async def _inital_setup_scheduled_background_tasks() -> AsyncIOScheduler:
    await _wait_for_datascheme_healthy()
    await _fence_stale_running_jobs()
    await _recover_drug_imports()
    log.info("Setup background tasks.....")
    background_jobs: List[WorkerJob] = []
    try:
        async with get_async_session_context() as session:
            async with WorkerJobCRUD.crud_context(session) as worker_job_crud:
                c = await worker_job_crud.count()
                worker_job_crud: WorkerJobCRUD = worker_job_crud
                background_jobs: List[WorkerJob] = await worker_job_crud.list(
                    filter_intervalled_job=True
                )
            log.debug(f"Following Background jobs found for setup: {background_jobs}")
    except Exception as e:
        log.info(f"Querying Background Jobs for inital setup failed {e}")
        raise e
    scheduler = AsyncIOScheduler(
        job_defaults={"max_instances": 1},
        executors={
            "default": AsyncIOExecutor(),
        },
    )
    log.debug(f"Register background job: {background_jobs}")
    for b_job in background_jobs:
        task_class = import_task_class(Tasks[b_job.task_name].value)
        trigger, extra_job_args = _build_trigger_for_job(b_job)
        log.info(f"Add Scheduled job {task_class} with trigger {trigger}")
        scheduler.add_job(
            func=task_runner,
            kwargs={
                "task_class": task_class,
                "job": b_job,
                "task_params": b_job.task_params,
                "instant_run": True,
            },
            trigger=trigger,
            **extra_job_args,
        )
    return scheduler


def _start_background_scheduler(event_loop=None):
    _worker_init(_log_queue)
    if event_loop is None:
        event_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(event_loop)
    background_scheduler = event_loop.run_until_complete(
        _inital_setup_scheduled_background_tasks()
    )
    try:
        log.info(" Start background job scheduler...")
        background_scheduler._eventloop = event_loop
        background_scheduler.start()
    except KeyboardInterrupt:
        log.info("Shutdown background worker...")
        background_scheduler.shutdown()
    log.info("Start background worker event loop")
    event_loop.run_forever()


def run_background_worker(
    run_in_extra_process: bool = True,
    event_loop: Optional[asyncio.AbstractEventLoop] = None,
) -> Optional[multiprocessing.Process]:
    if run_in_extra_process:
        log.info("Start background worker in extra process...")
        background_worker_process = multiprocessing.Process(
            target=_start_background_scheduler, name="DZDMedLogBackgroundWorker"
        )
        background_worker_process.start()
        log.info(f"Started background worker (Process: {background_worker_process})")
        return background_worker_process
    else:
        log.info("Start background worker...")
        start_event_loop = False
        if event_loop is None:
            try:
                event_loop = asyncio.get_running_loop()
            except RuntimeError:
                event_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(event_loop)
                start_event_loop = True
        event_loop.create_task(_start_background_scheduler())
        if start_event_loop:
            event_loop.run_until_complete()
        return None
