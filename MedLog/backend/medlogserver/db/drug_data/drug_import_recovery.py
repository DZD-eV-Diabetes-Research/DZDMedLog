"""Recovery of drug data imports that failed or were interrupted (issue #411).

An import commits in batches. When it fails, or the background worker stops in
the middle of it, the dataset version row stays at `running` or `failed` and the
rows written so far stay in the database. Without this module nothing ever
touched such a version again: the release counted as imported, was never
downloaded again, and its partial rows were never removed.

`DrugImportRecovery.recover_after_worker_start()` runs once when the background
worker starts, before any job runs. It relies on exactly one background worker:
a `running` version at that moment can only be left over from a worker that
stopped. `schedule_retries()` also runs before every automatic update check.

All lookups are limited to the configured importer's (non custom) dataset versions.
"""

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional
import datetime

from sqlmodel import func, select
from sqlalchemy.sql.operators import is_

from medlogserver.config import Config
from medlogserver.db._session import get_async_session_context
from medlogserver.db.drug_data.importers._base import (
    DrugDataSetImporterBase,
    count_started_import_attempts,
    newer_releases_not_failed,
    newest_failed_release,
)
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.log import get_logger
from medlogserver.model.drug_data.drug import DrugData
from medlogserver.model.drug_data.drug_dataset_version import (
    DrugDataSetVersion,
    select_current_active_dataset_version,
)
from medlogserver.model.worker_job import WorkerJob, WorkerJobCreate, WorkerJobState
from medlogserver.utils import get_now_datetime, highest_version, is_version_higher
from medlogserver.worker.tasks import Tasks

log = get_logger(modulename="DrugImportRecovery")
config = Config()

# Statuses of a dataset version that is waiting for or in its import.
_IN_FLIGHT_STATUSES = ("queued", "running")

INTERRUPTED_IMPORT_ERROR = (
    "Import interrupted: the background worker stopped before the import finished. "
    "{drug_count} drugs had been imported."
)


@dataclass
class DrugImportRecoveryReport:
    """What one recovery run changed. Used for logging and tests."""

    interrupted_versions: List[DrugDataSetVersion] = field(default_factory=list)
    activated_version: Optional[DrugDataSetVersion] = None
    superseded_versions: List[DrugDataSetVersion] = field(default_factory=list)
    versions_without_source: List[DrugDataSetVersion] = field(default_factory=list)
    queued_jobs: List[WorkerJob] = field(default_factory=list)
    retry_version: Optional[DrugDataSetVersion] = None
    stale_index_lock_reset: bool = False

    @property
    def changed_anything(self) -> bool:
        return bool(
            self.interrupted_versions
            or self.activated_version
            or self.superseded_versions
            or self.versions_without_source
            or self.queued_jobs
            or self.retry_version
            or self.stale_index_lock_reset
        )


def _sort_time(row: DrugDataSetVersion) -> datetime.datetime:
    """When a version row was last worked on, for "newest attempt first" ordering."""
    moment = row.import_end_datetime_utc or row.import_start_datetime_utc
    if moment is None:
        return datetime.datetime.min
    # SQLite returns naive, PostgreSQL aware timestamps. All are UTC.
    return moment.replace(tzinfo=None)


def _version_tag(version: str) -> str:
    return f"version:{version}"


def _is_index_only_job(job: WorkerJob) -> bool:
    return bool((job.task_params or {}).get("index_only"))


class DrugImportRecovery:
    def __init__(self, importer: Optional[DrugDataSetImporterBase] = None):
        if importer is None:
            from medlogserver.db.drug_data.importers import DRUG_IMPORTERS

            importer = DRUG_IMPORTERS[config.DRUG_IMPORTER_PLUGIN]()
        self.importer = importer

    # ------------------------------------------------------------------ entry points

    async def recover_after_worker_start(self) -> DrugImportRecoveryReport:
        """Repair the drug import state left by a worker that stopped.

        Call it only at worker start, before any job runs. In this order it:

        1. marks `running` versions as failed (the import was interrupted),
        2. activates a version that finished but was never activated, or marks it
           superseded when a newer version is active,
        3. marks `queued` versions whose source files are gone as failed (not
           counted as an attempt),
        4. queues a loader job for `queued` versions that have none,
        5. queues a search index rebuild when the index is not built from the
           active version (it never imports anything, so the import hours do not
           hold it back, and the job runner runs it before any import),
        6. schedules a retry of a failed release (see `schedule_retries()`),
        7. queues the cleaning job when failed or replaced versions still hold rows,
        8. queues the export schema build when the active version has none (an
           import that was stopped after its activation never queued it).

        Every step is idempotent, so a second run changes nothing.
        """
        report = DrugImportRecoveryReport()
        report.interrupted_versions = await self._fail_interrupted_imports()
        await self._activate_or_supersede_unactivated_versions(report)
        report.versions_without_source = await self._fail_queued_imports_without_source()
        report.queued_jobs.extend(await self._ensure_load_job_for_queued_imports())
        index_job = await self._ensure_search_index_matches_active_version(report)
        if index_job is not None:
            report.queued_jobs.append(index_job)
        retry = await self.schedule_retries()
        if retry is not None:
            report.retry_version, retry_job = retry
            report.queued_jobs.append(retry_job)
        cleaning_job = await self._ensure_cleaning_job_if_needed()
        if cleaning_job is not None:
            report.queued_jobs.append(cleaning_job)
        export_schema_job = await self._ensure_export_schema_build_if_missing()
        if export_schema_job is not None:
            report.queued_jobs.append(export_schema_job)
        if report.changed_anything:
            log.info(
                "Drug import recovery at worker start: "
                f"{len(report.interrupted_versions)} interrupted import(s) marked as failed, "
                f"activated: {report.activated_version.dataset_version if report.activated_version else 'none'}, "
                f"{len(report.superseded_versions)} superseded, "
                f"{len(report.versions_without_source)} queued import(s) without source files, "
                f"retry: {report.retry_version.dataset_version if report.retry_version else 'none'}, "
                f"queued jobs: {[job.task_name for job in report.queued_jobs]}."
            )
        else:
            log.debug("Drug import recovery at worker start: nothing to do.")
        return report

    async def schedule_retries(
        self,
    ) -> Optional[tuple[DrugDataSetVersion, WorkerJob]]:
        """Try a failed release again, from its local files if they are still complete.

        Only the newest release whose rows all failed is considered, and only when
        it is newer than every imported release and no newer release is queued or
        importing. When it reached `DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS` started
        attempts, nothing happens until a newer release appears or an administrator
        starts the update by hand.

        With complete local files a new queued version row plus a loader job is
        created. Without them nothing is created here: the remote update check
        offers the release again, so the automatic update (or a manual update)
        downloads it again.

        Safe to call while the worker runs: it never touches a queued or running row.

        Returns:
            The new queued version row and its loader job, or None.
        """
        # The same rules decide which downloaded files the storage cleanup keeps
        # (see `release_waiting_for_retry()`), so a retry finds its files.
        rows = await self._list_versions()
        version = newest_failed_release(rows)
        if version is None:
            return None

        newer_in_flight = newer_releases_not_failed(rows, version)
        if newer_in_flight:
            log.info(
                f"Drug data release `{version}` failed before, but the newer release "
                f"`{highest_version(newer_in_flight)}` is already queued or being imported. "
                "No retry."
            )
            return None

        failed_rows = sorted(
            (r for r in rows if r.dataset_version == version),
            key=_sort_time,
            reverse=True,
        )
        attempts = count_started_import_attempts(failed_rows).get(version, 0)
        max_attempts = config.DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS
        if attempts >= max_attempts:
            last_error = next(
                (r.import_error for r in failed_rows if r.import_error), None
            )
            log.error(
                f"Giving up on drug data release `{version}` after {attempts} failed import "
                f"attempt(s) (DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS={max_attempts}). It is tried "
                "again when a newer release is published or an administrator starts the "
                f"update by hand. Last error: {_last_error_line(last_error)}"
            )
            return None

        for failed_row in failed_rows:
            if failed_row.import_path and await self.importer.source_dir_is_complete(
                failed_row.import_path
            ):
                return await self._queue_retry_from_local_files(
                    failed_row, attempts, max_attempts
                )

        if self.importer.capabilities.can_download_remote_updates:
            message = (
                f"Drug data release `{version}` failed {attempts} of {max_attempts} time(s) "
                "and its files are no longer complete on disk. It will be downloaded again "
                "by the next automatic update run or a manual update."
            )
            if config.DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB:
                log.info(message)
            else:
                log.warning(
                    message
                    + " Automatic updates are off (DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB), "
                    "so an administrator has to start the update."
                )
        else:
            log.error(
                f"Drug data release `{version}` failed {attempts} of {max_attempts} time(s) "
                f"and its files are missing or incomplete at `{failed_rows[0].import_path}`. "
                f"The drug importer `{config.DRUG_IMPORTER_PLUGIN}` can not download it again. "
                "Manual action needed: provide the release files again."
            )
        return None

    # ------------------------------------------------------------------ steps

    async def _list_versions(self) -> List[DrugDataSetVersion]:
        async with get_async_session_context() as session:
            result = await session.exec(
                select(DrugDataSetVersion).where(
                    DrugDataSetVersion.dataset_source_name
                    == self.importer.dataset_name,
                    is_(DrugDataSetVersion.is_custom_drugs_collection, False),
                )
            )
            return list(result.all())

    async def _get_active_version(self) -> Optional[DrugDataSetVersion]:
        async with get_async_session_context() as session:
            result = await session.exec(
                select_current_active_dataset_version(self.importer.dataset_name)
            )
            return result.one_or_none()

    async def _fail_interrupted_imports(self) -> List[DrugDataSetVersion]:
        """Mark every `running` version as failed. At worker start none can be live."""
        changed = []
        async with get_async_session_context() as session:
            running_rows = (
                await session.exec(
                    select(DrugDataSetVersion).where(
                        DrugDataSetVersion.dataset_source_name
                        == self.importer.dataset_name,
                        is_(DrugDataSetVersion.is_custom_drugs_collection, False),
                        DrugDataSetVersion.import_status == "running",
                    )
                )
            ).all()
            now = get_now_datetime()
            for row in running_rows:
                drug_count = (
                    await session.exec(
                        select(func.count(DrugData.id)).where(
                            DrugData.source_dataset_id == row.id
                        )
                    )
                ).one()
                row.import_status = "failed"
                row.import_end_datetime_utc = now
                row.import_error = INTERRUPTED_IMPORT_ERROR.format(
                    drug_count=drug_count
                )
                session.add(row)
                changed.append(row)
                log.warning(
                    f"Drug dataset `{row.dataset_source_name}` version `{row.dataset_version}` "
                    f"(id {row.id}) was still marked as importing. The import was interrupted "
                    f"after {drug_count} drugs. Marked as failed; its partial rows will be "
                    "removed and the release imported again."
                )
            await session.commit()
        return changed

    async def _activate_or_supersede_unactivated_versions(
        self, report: DrugImportRecoveryReport
    ):
        """Handle versions whose import finished but which were never activated.

        Older MedLog versions marked an import done and activated it in two commits.
        A stop in between left a complete version that nothing used and nothing
        imported again. The newest such version is activated when it is newer than
        the active one. The others are marked as superseded (failed), so the
        cleaner removes their drugs.
        """
        async with get_async_session_context() as session:
            orphans = list(
                (
                    await session.exec(
                        select(DrugDataSetVersion).where(
                            DrugDataSetVersion.dataset_source_name
                            == self.importer.dataset_name,
                            is_(DrugDataSetVersion.is_custom_drugs_collection, False),
                            DrugDataSetVersion.import_status == "done",
                            is_(DrugDataSetVersion.current_active, None),
                            is_(DrugDataSetVersion.activated_date_datetime_utc, None),
                        )
                    )
                ).all()
            )
        if not orphans:
            return
        active = await self._get_active_version()
        newest = highest_version([o.dataset_version for o in orphans])
        to_activate = None
        if active is None or is_version_higher(newest, active.dataset_version):
            to_activate = next(o for o in orphans if o.dataset_version == newest)
            await self._activate(to_activate)
            report.activated_version = to_activate
            active = to_activate
        to_supersede = [o for o in orphans if o is not to_activate]
        if to_supersede:
            await self._mark_superseded(to_supersede, active)
            report.superseded_versions.extend(to_supersede)

    async def _activate(self, row: DrugDataSetVersion):
        log.warning(
            f"Drug dataset `{row.dataset_source_name}` version `{row.dataset_version}` "
            f"(id {row.id}) was imported completely but never activated. Activating it now."
        )
        previous = self.importer._ensured_dataset_version
        self.importer._ensured_dataset_version = row
        try:
            await self.importer.activate_dataset()
        finally:
            self.importer._ensured_dataset_version = previous

    async def _mark_superseded(
        self,
        rows: List[DrugDataSetVersion],
        active: Optional[DrugDataSetVersion],
    ):
        active_name = active.dataset_version if active else "none"
        async with get_async_session_context() as session:
            now = get_now_datetime()
            for row in rows:
                row.import_status = "failed"
                row.import_end_datetime_utc = row.import_end_datetime_utc or now
                row.import_error = (
                    f"Superseded: the import finished but the version was never "
                    f"activated, and version `{active_name}` is active."
                )
                session.add(row)
                log.warning(
                    f"Drug dataset `{row.dataset_source_name}` version `{row.dataset_version}` "
                    f"(id {row.id}) was imported but never activated, and `{active_name}` is "
                    "active. Marked as superseded."
                )
            await session.commit()

    async def _fail_queued_imports_without_source(self) -> List[DrugDataSetVersion]:
        """Mark queued versions whose files are gone as failed, not as an attempt.

        The default download directory is under /tmp, so after a container restart
        the files of a release that waited for its import are usually gone.
        """
        changed = []
        async with get_async_session_context() as session:
            queued_rows = (
                await session.exec(
                    select(DrugDataSetVersion).where(
                        DrugDataSetVersion.dataset_source_name
                        == self.importer.dataset_name,
                        is_(DrugDataSetVersion.is_custom_drugs_collection, False),
                        DrugDataSetVersion.import_status == "queued",
                    )
                )
            ).all()
            for row in queued_rows:
                if await self.importer.source_dir_is_complete(row.import_path):
                    continue
                row.import_status = "failed"
                # import_start stays NULL: this does not count as an import attempt
                row.import_end_datetime_utc = get_now_datetime()
                row.import_error = (
                    f"Import source files missing or incomplete at `{row.import_path}`."
                )
                session.add(row)
                changed.append(row)
                log.warning(
                    f"Queued drug dataset `{row.dataset_source_name}` version "
                    f"`{row.dataset_version}` (id {row.id}) can not be imported: its files at "
                    f"`{row.import_path}` are missing or incomplete. Marked as failed."
                )
            await session.commit()
        return changed

    async def _ensure_load_job_for_queued_imports(self) -> List[WorkerJob]:
        """Queue a loader job for every queued version that has none.

        A queued version whose loader job was closed by a worker restart, or never
        created, would otherwise wait for ever and block its release.
        """
        queued_jobs = []
        for row in await self._list_versions():
            if row.import_status != "queued":
                continue
            job = await self._queue_job_once(
                task=Tasks.DRUG_DATA_LOAD,
                tags=[
                    "drug-loading",
                    "drug-import-recovery",
                    _version_tag(row.dataset_version),
                ],
                is_same=lambda job, v=row.dataset_version: not _is_index_only_job(job)
                and _version_tag(v) in job.tags,
            )
            if job is not None:
                queued_jobs.append(job)
        return queued_jobs

    async def _queue_retry_from_local_files(
        self, failed_row: DrugDataSetVersion, attempts: int, max_attempts: int
    ) -> tuple[DrugDataSetVersion, WorkerJob]:
        retry_row = DrugDataSetVersion(
            dataset_version=failed_row.dataset_version,
            dataset_source_name=failed_row.dataset_source_name,
            dataset_link=failed_row.dataset_link,
            is_custom_drugs_collection=False,
            current_active=None,
            import_path=failed_row.import_path,
            import_status="queued",
        )
        async with get_async_session_context() as session:
            session.add(retry_row)
            await session.commit()
            await session.refresh(retry_row)
        job = await self._create_job(
            task=Tasks.DRUG_DATA_LOAD,
            tags=[
                "drug-loading",
                "drug-import-retry",
                _version_tag(failed_row.dataset_version),
                f"retryOfDatasetVersionID:{failed_row.id}",
            ],
        )
        log.info(
            f"Retry the import of drug data release `{failed_row.dataset_version}` from "
            f"`{failed_row.import_path}` (attempt {attempts + 1} of {max_attempts})."
        )
        return retry_row, job

    async def _ensure_search_index_matches_active_version(
        self, report: DrugImportRecoveryReport
    ) -> Optional[WorkerJob]:
        """Queue an index rebuild when the index was not built from the active version.

        Covers an index built from an import that never finished (it pointed at the
        partial version for good), and an index whose build was interrupted. The
        build lock is reset here: at worker start no build can be running.
        """
        from medlogserver.db.drug_data.drug_search import SEARCH_ENGINES
        from medlogserver.db.drug_data.drug_search.search_module_generic_sql import (
            GenericSQLDrugSearchEngine,
        )

        if SEARCH_ENGINES[config.DRUG_SEARCHENGINE_CLASS] is not GenericSQLDrugSearchEngine:
            return None
        search_engine = GenericSQLDrugSearchEngine()
        state = await search_engine._get_state()
        if state.index_build_up_in_process:
            log.warning(
                "The drug search index build was interrupted by a stop of the background "
                "worker. Resetting its lock, the index will be rebuilt."
            )
            state.index_build_up_in_process = False
            state.index_build_started_at = None
            state.last_index_build_based_on_drug_datasetversion_id = None
            state = await search_engine._save_state(state)
            report.stale_index_lock_reset = True

        active = await self._get_active_version()
        if active is None:
            return None
        if state.last_index_build_based_on_drug_datasetversion_id == active.id:
            return None
        job = await self._queue_job_once(
            task=Tasks.DRUG_DATA_LOAD,
            tags=["drug-loading", "search-index-rebuild", "drug-import-recovery"],
            task_params={"index_only": True},
            is_same=_is_index_only_job,
        )
        if job is not None:
            log.info(
                f"The drug search index was not built from the active drug dataset version "
                f"`{active.dataset_version}`. Queued a rebuild."
            )
        return job

    async def _ensure_cleaning_job_if_needed(self) -> Optional[WorkerJob]:
        from medlogserver.worker.tasks.drug_data_remove_obsolete_drug_entries import (
            select_dataset_versions_to_clean,
        )

        async with get_async_session_context() as session:
            to_clean = (
                await session.exec(select_dataset_versions_to_clean().limit(1))
            ).first()
        if to_clean is None:
            return None
        return await self._queue_job_once(
            task=Tasks.DRUG_DATA_CLEANING,
            tags=["drug-cleaning", "drug-import-recovery"],
        )

    async def _ensure_export_schema_build_if_missing(self) -> Optional[WorkerJob]:
        """Queue the export schema build when the active version has no schemas.

        An import queues the build as a follow-up job after its search index build.
        A worker stop in between left the active version without export schemas,
        and with a separate worker container nothing else queued the build until
        the web server restarted.
        """
        from medlogserver.worker.tasks.export_schema_build import (
            queue_export_schema_build_if_missing,
        )

        try:
            return await queue_export_schema_build_if_missing()
        except Exception:
            log.exception(
                "Could not queue the export schema build for the active drug dataset."
            )
            return None

    # ------------------------------------------------------------------ jobs

    async def _queue_job_once(
        self,
        task: Tasks,
        tags: List[str],
        task_params: Optional[Dict] = None,
        is_same: Optional[Callable[[WorkerJob], bool]] = None,
    ) -> Optional[WorkerJob]:
        """Create a job unless a queued or running job of the task already covers it."""
        async with get_async_session_context() as session:
            async with WorkerJobCRUD.crud_context(session) as worker_job_crud:
                worker_job_crud: WorkerJobCRUD = worker_job_crud
                pending = [
                    job
                    for job in await worker_job_crud.list(filter_task=task)
                    if job.get_state() in (WorkerJobState.QUEUED, WorkerJobState.RUNNING)
                    and not job.interval_params
                ]
        if any(is_same(job) if is_same else True for job in pending):
            return None
        return await self._create_job(task, tags, task_params)

    async def _create_job(
        self, task: Tasks, tags: List[str], task_params: Optional[Dict] = None
    ) -> WorkerJob:
        async with get_async_session_context() as session:
            async with WorkerJobCRUD.crud_context(session) as worker_job_crud:
                return await worker_job_crud.create(
                    WorkerJobCreate(
                        task_name=task.name,
                        task_params=task_params,
                        tags=tags,
                        user_id=None,
                    )
                )


def _last_error_line(text: Optional[str]) -> str:
    if not text:
        return "unknown"
    lines = [line for line in text.strip().splitlines() if line.strip()]
    # a traceback ends with the exception line, a plain message is one line
    return lines[-1] if lines else "unknown"
