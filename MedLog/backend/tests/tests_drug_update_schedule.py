"""Tests for the schedule of the automatic drug data update (issue #411).

DRUG_DATA_IMPORT_ALLOWED_HOURS now covers the whole automatic update: the check
for a new release, its download and its import.

- The setting is validated: an empty list or hours outside 0 to 23 stop the start.
- `Config.drug_data_import_allowed_at` decides in UTC, whatever time zone the
  given moment is in.
- With hours set, the worker schedules the auto updater at the start of each
  allowed hour (UTC) and not at its start. Every other interval job is unchanged.
- The auto updater skips a run outside the allowed hours.
- A queued drug data load job only waits outside the allowed hours when it was
  not started by a user, is no search index rebuild, and drug data is already
  imported.

Most tests need no database. The ad-hoc runner test uses the isolated database,
so the lookup of the active dataset runs on SQLite and, on `--db=postgres` runs,
on PostgreSQL.
"""

import asyncio
import datetime
import json
import uuid
from typing import List, Optional

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from pydantic import ValidationError

from medlogserver.model.__tables__ import all_tables  # noqa: F401  (registers metadata)
from medlogserver.config import Config
from medlogserver.db.drug_data.importers import DRUG_IMPORTERS
from medlogserver.model.drug_data import DrugDataSetVersion
from medlogserver.model.worker_job import WorkerJob
from medlogserver.worker import worker as worker_module
from medlogserver.worker.tasks import Tasks
from medlogserver.worker.tasks import drug_data_auto_updater
from medlogserver.worker.tasks import run_ad_hoc_jobs
from medlogserver.worker.tasks.drug_data_auto_updater import (
    DrugDataAutoUpdater,
    TaskDrugDataAutoUpdater,
)
from medlogserver.worker.tasks.run_ad_hoc_jobs import (
    WorkerAdHocJobRunner,
    drug_data_load_must_wait,
)

from isolated_db import isolated_db  # noqa: F401

UTC = datetime.timezone.utc
HOURS_ENV = "DRUG_DATA_IMPORT_ALLOWED_HOURS"


#####
# Helpers
#####


def _config(monkeypatch, hours: Optional[List[int]]) -> Config:
    """A Config with DRUG_DATA_IMPORT_ALLOWED_HOURS set the way an admin sets it."""
    if hours is None:
        monkeypatch.delenv(HOURS_ENV, raising=False)
    else:
        monkeypatch.setenv(HOURS_ENV, json.dumps(hours))
    return Config()


def _job(
    task: Tasks,
    user_id: Optional[uuid.UUID] = None,
    task_params: Optional[dict] = None,
    interval_params: Optional[dict] = None,
) -> WorkerJob:
    return WorkerJob(
        id=uuid.uuid4(),
        task_name=task.name,
        user_id=user_id,
        task_params=task_params,
        interval_params=interval_params,
        tags=[],
    )


def _hour_outside_window_now() -> int:
    """An hour far from now, so a test can not cross into it while it runs."""
    return (datetime.datetime.now(UTC).hour + 12) % 24


#####
# Validation
#####


@pytest.mark.parametrize(
    "env_value, expected",
    [
        ("[2, 3]", [2, 3]),
        ("[5, 2, 2]", [2, 5]),
        ("[23, 0, 22, 1]", [0, 1, 22, 23]),
        ("[0]", [0]),
        ("[23]", [23]),
    ],
)
def test_allowed_hours_are_sorted_and_unique(monkeypatch, env_value, expected):
    monkeypatch.setenv(HOURS_ENV, env_value)
    assert Config().DRUG_DATA_IMPORT_ALLOWED_HOURS == expected


def test_allowed_hours_unset_is_none(monkeypatch):
    monkeypatch.delenv(HOURS_ENV, raising=False)
    assert Config().DRUG_DATA_IMPORT_ALLOWED_HOURS is None


@pytest.mark.parametrize(
    "env_value, message",
    [
        ("[]", "must not be an empty list"),
        ("[24]", r"from 0 to 23 \(UTC\), got \[24\]"),
        ("[-1, 2]", r"got \[-1\]"),
        ("[2, 3, 25, 30]", r"got \[25, 30\]"),
    ],
)
def test_invalid_allowed_hours_stop_the_start(monkeypatch, env_value, message):
    monkeypatch.setenv(HOURS_ENV, env_value)
    with pytest.raises(ValidationError, match=message) as error:
        Config()
    assert HOURS_ENV in str(error.value)


#####
# Config.drug_data_import_allowed_at
#####


def test_allowed_at_without_hours_is_always_true(monkeypatch):
    cfg = _config(monkeypatch, None)
    for hour in range(24):
        assert cfg.drug_data_import_allowed_at(
            datetime.datetime(2026, 11, 30, hour, 30, tzinfo=UTC)
        )
    assert cfg.drug_data_import_allowed_at()


def test_allowed_at_uses_the_utc_hour(monkeypatch):
    cfg = _config(monkeypatch, [2, 3])
    assert cfg.drug_data_import_allowed_at(datetime.datetime(2026, 11, 30, 2, 0, tzinfo=UTC))
    assert cfg.drug_data_import_allowed_at(datetime.datetime(2026, 11, 30, 3, 59, 59, tzinfo=UTC))
    assert not cfg.drug_data_import_allowed_at(datetime.datetime(2026, 11, 30, 4, 0, tzinfo=UTC))
    assert not cfg.drug_data_import_allowed_at(datetime.datetime(2026, 11, 30, 1, 59, tzinfo=UTC))


def test_allowed_at_converts_other_time_zones_to_utc(monkeypatch):
    cfg = _config(monkeypatch, [2, 3])
    summer = datetime.timezone(datetime.timedelta(hours=2))  # Germany in summer
    winter = datetime.timezone(datetime.timedelta(hours=1))  # Germany in winter
    # 04:30 local in summer and 03:30 local in winter are both 02:30 UTC
    assert cfg.drug_data_import_allowed_at(datetime.datetime(2026, 7, 1, 4, 30, tzinfo=summer))
    assert cfg.drug_data_import_allowed_at(datetime.datetime(2026, 1, 1, 3, 30, tzinfo=winter))
    # 02:30 local in summer is 00:30 UTC
    assert not cfg.drug_data_import_allowed_at(datetime.datetime(2026, 7, 1, 2, 30, tzinfo=summer))


def test_allowed_at_takes_a_naive_moment_as_utc(monkeypatch):
    cfg = _config(monkeypatch, [2, 3])
    assert cfg.drug_data_import_allowed_at(datetime.datetime(2026, 11, 30, 2, 30))
    assert not cfg.drug_data_import_allowed_at(datetime.datetime(2026, 11, 30, 4, 30))


def test_allowed_at_handles_a_window_across_midnight(monkeypatch):
    cfg = _config(monkeypatch, [23, 0])
    assert cfg.drug_data_import_allowed_at(datetime.datetime(2026, 11, 30, 23, 10, tzinfo=UTC))
    assert cfg.drug_data_import_allowed_at(datetime.datetime(2026, 12, 1, 0, 50, tzinfo=UTC))
    assert not cfg.drug_data_import_allowed_at(datetime.datetime(2026, 12, 1, 1, 0, tzinfo=UTC))
    assert not cfg.drug_data_import_allowed_at(datetime.datetime(2026, 11, 30, 22, 59, tzinfo=UTC))


def test_allowed_at_defaults_to_now(monkeypatch):
    cfg = _config(monkeypatch, [_hour_outside_window_now()])
    assert cfg.drug_data_import_allowed_at() is False
    cfg = _config(monkeypatch, list(range(24)))
    assert cfg.drug_data_import_allowed_at() is True


#####
# Worker trigger
#####


def test_auto_updater_runs_at_the_allowed_hours_in_utc(monkeypatch):
    cfg = _config(monkeypatch, [3, 2])
    job = _job(Tasks.DRUG_DATA_AUTO_UPDATER, interval_params={"days": 1})

    trigger, extra = worker_module._build_trigger_for_job(job, cfg)

    assert isinstance(trigger, CronTrigger)
    assert trigger.timezone.utcoffset(None) == datetime.timedelta(0)
    # the first run follows the schedule, not the worker start
    assert "next_run_time" not in extra
    assert extra == {"misfire_grace_time": worker_module.DRUG_UPDATE_MISFIRE_GRACE_TIME_SEC}
    assert worker_module.DRUG_UPDATE_MISFIRE_GRACE_TIME_SEC == 3600

    now = datetime.datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    first = trigger.get_next_fire_time(None, now)
    assert first == datetime.datetime(2026, 12, 1, 2, 0, tzinfo=UTC)
    second = trigger.get_next_fire_time(first, first + datetime.timedelta(seconds=1))
    assert second == datetime.datetime(2026, 12, 1, 3, 0, tzinfo=UTC)
    third = trigger.get_next_fire_time(second, second + datetime.timedelta(seconds=1))
    assert third == datetime.datetime(2026, 12, 2, 2, 0, tzinfo=UTC)


def test_auto_updater_trigger_ignores_the_local_time_zone(monkeypatch):
    """A worker container with TZ set must still fire at the UTC hours."""
    cfg = _config(monkeypatch, [2])
    job = _job(Tasks.DRUG_DATA_AUTO_UPDATER, interval_params={"days": 1})
    trigger, _ = worker_module._build_trigger_for_job(job, cfg)

    berlin_summer = datetime.timezone(datetime.timedelta(hours=2))
    now = datetime.datetime(2026, 7, 1, 12, 0, tzinfo=berlin_summer)
    fire = trigger.get_next_fire_time(None, now)
    assert fire.astimezone(UTC) == datetime.datetime(2026, 7, 2, 2, 0, tzinfo=UTC)


def test_auto_updater_trigger_window_across_midnight(monkeypatch):
    cfg = _config(monkeypatch, [22, 23, 0, 1])
    job = _job(Tasks.DRUG_DATA_AUTO_UPDATER, interval_params={"days": 1})
    trigger, _ = worker_module._build_trigger_for_job(job, cfg)

    fire = trigger.get_next_fire_time(None, datetime.datetime(2026, 11, 30, 23, 30, tzinfo=UTC))
    assert fire == datetime.datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    fire = trigger.get_next_fire_time(None, datetime.datetime(2026, 12, 1, 1, 30, tzinfo=UTC))
    assert fire == datetime.datetime(2026, 12, 1, 22, 0, tzinfo=UTC)


def test_auto_updater_without_hours_keeps_the_interval_and_runs_at_start(monkeypatch):
    cfg = _config(monkeypatch, None)
    job = _job(Tasks.DRUG_DATA_AUTO_UPDATER, interval_params={"days": 1})

    before = datetime.datetime.now()
    trigger, extra = worker_module._build_trigger_for_job(job, cfg)

    assert isinstance(trigger, IntervalTrigger)
    assert trigger.interval == datetime.timedelta(days=1)
    assert set(extra) == {"next_run_time"}
    assert before <= extra["next_run_time"] <= datetime.datetime.now()


@pytest.mark.parametrize("task", [Tasks.RUN_ADHOC_JOBS, Tasks.CLEAN_TOKENS])
def test_other_interval_jobs_are_unchanged_by_the_allowed_hours(monkeypatch, task):
    cfg = _config(monkeypatch, [2, 3])
    job = _job(task, interval_params={"seconds": 10})

    trigger, extra = worker_module._build_trigger_for_job(job, cfg)

    assert isinstance(trigger, IntervalTrigger)
    assert trigger.interval == datetime.timedelta(seconds=10)
    assert set(extra) == {"next_run_time"}


async def _noop():
    pass


def _scheduled_next_run(job: WorkerJob, cfg: Config) -> Optional[datetime.datetime]:
    """Add the job the way the worker does and read its next run time."""

    async def scenario():
        scheduler = AsyncIOScheduler(job_defaults={"max_instances": 1})
        trigger, extra = worker_module._build_trigger_for_job(job, cfg)
        scheduled = scheduler.add_job(func=_noop, trigger=trigger, **extra)
        scheduler.start(paused=True)
        try:
            return scheduler.get_job(scheduled.id).next_run_time
        finally:
            scheduler.shutdown(wait=False)

    return asyncio.run(scenario())


def test_scheduled_auto_updater_is_not_paused(monkeypatch):
    """Passing next_run_time=None would add the job paused, so it would never run."""
    hours = [2, 3]
    cfg = _config(monkeypatch, hours)
    before = datetime.datetime.now(UTC)

    next_run = _scheduled_next_run(
        _job(Tasks.DRUG_DATA_AUTO_UPDATER, interval_params={"days": 1}), cfg
    )

    assert next_run is not None
    next_run_utc = next_run.astimezone(UTC)
    assert next_run_utc > before
    assert next_run_utc.hour in hours
    assert (next_run_utc.minute, next_run_utc.second) == (0, 0)
    assert next_run_utc - before <= datetime.timedelta(days=1)


def test_scheduled_interval_job_runs_at_start(monkeypatch):
    cfg = _config(monkeypatch, [2, 3])
    before = datetime.datetime.now(UTC)

    next_run = _scheduled_next_run(
        _job(Tasks.CLEAN_TOKENS, interval_params={"seconds": 10}), cfg
    )

    assert next_run is not None
    assert abs(next_run.astimezone(UTC) - before) < datetime.timedelta(seconds=10)


#####
# Auto updater guard
#####


class _Recorder:
    def __init__(self):
        self.calls = 0

    async def __call__(self, *args, **kwargs):
        self.calls += 1


@pytest.fixture
def auto_updater_calls(monkeypatch):
    retries, update = _Recorder(), _Recorder()
    monkeypatch.setattr(TaskDrugDataAutoUpdater, "_schedule_import_retries", retries)
    monkeypatch.setattr(DrugDataAutoUpdater, "trigger_update", update)
    monkeypatch.setattr(drug_data_auto_updater.config, "DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB", True)
    return retries, update


def _run_auto_updater():
    task = TaskDrugDataAutoUpdater(job=_job(Tasks.DRUG_DATA_AUTO_UPDATER))
    return asyncio.run(task.work())


def test_auto_updater_skips_outside_the_allowed_hours(monkeypatch, auto_updater_calls):
    retries, update = auto_updater_calls
    monkeypatch.setattr(
        drug_data_auto_updater.config, HOURS_ENV, [_hour_outside_window_now()]
    )

    result = _run_auto_updater()

    assert result == "skipped: outside DRUG_DATA_IMPORT_ALLOWED_HOURS"
    assert (retries.calls, update.calls) == (0, 0)


@pytest.mark.parametrize("hours", [None, list(range(24))])
def test_auto_updater_runs_inside_the_allowed_hours(monkeypatch, auto_updater_calls, hours):
    retries, update = auto_updater_calls
    monkeypatch.setattr(drug_data_auto_updater.config, HOURS_ENV, hours)

    _run_auto_updater()

    assert (retries.calls, update.calls) == (1, 1)


def test_auto_updater_switched_off_does_nothing(monkeypatch, auto_updater_calls):
    retries, update = auto_updater_calls
    monkeypatch.setattr(drug_data_auto_updater.config, "DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB", False)
    monkeypatch.setattr(drug_data_auto_updater.config, HOURS_ENV, list(range(24)))

    _run_auto_updater()

    assert (retries.calls, update.calls) == (0, 0)


#####
# drug_data_load_must_wait
#####

OUTSIDE = datetime.datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
INSIDE = datetime.datetime(2026, 11, 30, 2, 30, tzinfo=UTC)
ADMIN = uuid.uuid4()


@pytest.mark.parametrize(
    "task, user_id, task_params, now, has_active_dataset, must_wait",
    [
        # the scheduled import of a new release waits for the window
        (Tasks.DRUG_DATA_LOAD, None, None, OUTSIDE, True, True),
        (Tasks.DRUG_DATA_LOAD, None, {"source_dir": "/x"}, OUTSIDE, True, True),
        (Tasks.DRUG_DATA_LOAD, None, {"index_only": False}, OUTSIDE, True, True),
        # inside the window nothing waits
        (Tasks.DRUG_DATA_LOAD, None, None, INSIDE, True, False),
        # an update started by an administrator
        (Tasks.DRUG_DATA_LOAD, ADMIN, None, OUTSIDE, True, False),
        # a search index rebuild
        (Tasks.DRUG_DATA_LOAD, None, {"index_only": True}, OUTSIDE, True, False),
        # the first import
        (Tasks.DRUG_DATA_LOAD, None, None, OUTSIDE, False, False),
        # other tasks never wait
        (Tasks.DRUG_DATA_UPDATE_DOWNLOAD, None, None, OUTSIDE, True, False),
        (Tasks.DRUG_DATA_CLEANING, None, None, OUTSIDE, True, False),
        (Tasks.DRUG_DATA_AUTO_UPDATER, None, None, OUTSIDE, True, False),
    ],
)
def test_drug_data_load_must_wait(
    monkeypatch, task, user_id, task_params, now, has_active_dataset, must_wait
):
    cfg = _config(monkeypatch, [2, 3])
    job = _job(task, user_id=user_id, task_params=task_params)
    assert drug_data_load_must_wait(job, cfg, now, has_active_dataset) is must_wait


def test_drug_data_load_never_waits_without_allowed_hours(monkeypatch):
    cfg = _config(monkeypatch, None)
    job = _job(Tasks.DRUG_DATA_LOAD)
    assert drug_data_load_must_wait(job, cfg, OUTSIDE, True) is False


#####
# Ad-hoc runner on a database
#####


def _version(version: str, status: str, current_active: Optional[bool]) -> DrugDataSetVersion:
    importer_name = Config().DRUG_IMPORTER_PLUGIN
    return DrugDataSetVersion(
        id=uuid.uuid4(),
        dataset_version=version,
        dataset_source_name=DRUG_IMPORTERS[importer_name]().dataset_name,
        dataset_link=None,
        is_custom_drugs_collection=False,
        current_active=current_active,
        import_status=status,
        import_start_datetime_utc=datetime.datetime.now(UTC),
    )


def _run_jobs(monkeypatch, jobs: List[WorkerJob]):
    """Run `_process_jobs` with fake tasks. Returns the started jobs and the number
    of active dataset lookups."""
    started: List[WorkerJob] = []
    lookups = []

    class _FakeTask:
        def __init__(self, job, task_params):
            self.job = job

        async def job_start(self):
            started.append(self.job)

    lookup = run_ad_hoc_jobs._has_active_drug_dataset

    async def counting_lookup():
        lookups.append(1)
        return await lookup()

    monkeypatch.setattr(run_ad_hoc_jobs, "import_task_class", lambda path: _FakeTask)
    monkeypatch.setattr(run_ad_hoc_jobs, "_has_active_drug_dataset", counting_lookup)
    asyncio.run(WorkerAdHocJobRunner()._process_jobs(jobs))
    return started, len(lookups)


def _seed(versions: List[DrugDataSetVersion]):
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            for version in versions:
                session.add(version)
            await session.commit()

    asyncio.run(scenario())


def test_runner_defers_only_the_scheduled_import_outside_the_window(
    isolated_db, monkeypatch
):
    # an active dataset plus a newer one that is still being imported
    _seed([_version("20240101", "done", True), _version("20250101", "running", None)])
    monkeypatch.setattr(run_ad_hoc_jobs.config, HOURS_ENV, [_hour_outside_window_now()])
    scheduled = _job(Tasks.DRUG_DATA_LOAD)
    manual = _job(Tasks.DRUG_DATA_LOAD, user_id=ADMIN)
    rebuild = _job(Tasks.DRUG_DATA_LOAD, task_params={"index_only": True})
    download = _job(Tasks.DRUG_DATA_UPDATE_DOWNLOAD)
    cleaning = _job(Tasks.DRUG_DATA_CLEANING)

    started, lookups = _run_jobs(
        monkeypatch, [scheduled, manual, rebuild, download, cleaning]
    )

    assert [job.id for job in started] == [
        manual.id,
        rebuild.id,
        download.id,
        cleaning.id,
    ]
    # only the scheduled import needed the database
    assert lookups == 1


def test_runner_starts_the_first_import_outside_the_window(isolated_db, monkeypatch):
    # nothing imported completely yet: only a version that is still being imported
    _seed([_version("20250101", "running", None)])
    monkeypatch.setattr(run_ad_hoc_jobs.config, HOURS_ENV, [_hour_outside_window_now()])
    first_import = _job(Tasks.DRUG_DATA_LOAD)

    started, lookups = _run_jobs(monkeypatch, [first_import])

    assert [job.id for job in started] == [first_import.id]
    assert lookups == 1


def test_runner_starts_every_job_inside_the_window(isolated_db, monkeypatch):
    _seed([_version("20240101", "done", True)])
    monkeypatch.setattr(run_ad_hoc_jobs.config, HOURS_ENV, list(range(24)))
    scheduled = _job(Tasks.DRUG_DATA_LOAD)

    started, lookups = _run_jobs(monkeypatch, [scheduled])

    assert [job.id for job in started] == [scheduled.id]
    assert lookups == 0


#####
# Order of the queued jobs
#####


def test_runner_runs_a_search_index_rebuild_before_other_jobs():
    """After a restart the recovery can queue a retry import next to an index rebuild.

    The rebuild takes far less time and brings the drug search back, so it runs
    first, whatever order the database returns. The other jobs keep their order.
    """
    retry = _job(Tasks.DRUG_DATA_LOAD)
    download = _job(Tasks.DRUG_DATA_UPDATE_DOWNLOAD)
    rebuild = _job(Tasks.DRUG_DATA_LOAD, task_params={"index_only": True})
    cleaning = _job(Tasks.DRUG_DATA_CLEANING)
    # an index_only parameter of another task means nothing
    other = _job(Tasks.DRUG_DATA_CLEANING, task_params={"index_only": True})

    ordered = run_ad_hoc_jobs.order_queued_jobs([retry, download, other, rebuild, cleaning])

    assert [job.id for job in ordered] == [
        rebuild.id,
        retry.id,
        download.id,
        other.id,
        cleaning.id,
    ]
