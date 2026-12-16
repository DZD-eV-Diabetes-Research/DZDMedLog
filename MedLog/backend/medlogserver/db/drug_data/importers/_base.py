from typing import (
    AsyncIterator,
    ClassVar,
    Dict,
    Final,
    Iterable,
    List,
    Literal,
    Optional,
    Self,
    Tuple,
    Type,
)
import asyncio
import traceback
import re
from pathlib import Path
from dataclasses import dataclass
import datetime
import time
from sqlmodel import select, and_, or_, update
from sqlalchemy.sql.operators import is_

from medlogserver.db._session import get_async_session_context
from medlogserver.model.drug_data.drug_dataset_version import (
    DrugDataSetVersion,
    select_current_active_dataset_version,
)
from medlogserver.model.drug_data._base import DrugModelTableBase
from medlogserver.model.drug_data.drug_attr_field_definition import (
    DrugAttrFieldDefinition,
    DrugAttrMultiRefFieldDefinitionAPIRead,
)
from medlogserver.model.drug_data.drug_code_system import DrugCodeSystem
from medlogserver.model.drug_data.drug_attr import DrugVal, DrugValRef
from medlogserver.model.drug_data.drug import DrugData
from medlogserver.utils import (
    PathContentHasher,
    get_now_datetime,
    sqlmodel_apply_updates,
    highest_version,
    is_version_higher,
)
from medlogserver.model.drug_data.drug import DrugAttrTypeName
from medlogserver.db.drug_data.importers._download_storage import (
    delete_storage_entries,
    select_releases_to_delete,
)

from medlogserver.db.app_state import AppState, AppStateCRUD

from medlogserver.log import get_logger
from medlogserver.config import Config

log = get_logger(modulename="DRUGIMPORT")
config = Config()


@dataclass
class DrugDataSetImporterCapabilities:
    can_check_for_remote_updates: bool = False
    can_download_remote_updates: bool = False
    can_be_triggered_for_manual_update: bool = False


@dataclass
class MarketAccessabilityDefinition:
    """Declares how an importer expresses "is this drug still obtainable".

    `DrugData.market_exit_date` alone is not enough for every source. MMI
    Pharmindex keeps packages that the supplier stopped distributing in its live
    catalog without giving them an exit date, and marks them only through a
    reference attribute (issue #360). An importer that has such an attribute
    points at it here; the search index then combines both signals.

    Attributes:
        field_name: Name of the `attrs_ref` field carrying the market status.
        accessable_values: The values of that field which mean "still on the
            market". Every other value counts as not accessible. A drug without
            a value for the field keeps counting as accessible, so custom drugs
            and partial imports do not silently disappear from search results.
    """

    field_name: str
    accessable_values: List[str]


# How much earlier than the cooldown a cached remote check counts as expired. The
# automatic update runs at the start of each hour in DRUG_DATA_IMPORT_ALLOWED_HOURS,
# exactly one default cooldown (3600 s) apart. A run that starts a few seconds earlier
# relative to the last one would otherwise get the cached answer and skip that hour.
REMOTE_CHECK_COOLDOWN_TOLERANCE_SEC = 300


def _remote_check_cooldown_expired(
    last_checked_iso: str | None,
    now: datetime.datetime,
    cooldown_sec: int | float,
) -> bool:
    """Tell whether the cached result of the remote version check is too old.

    The cache counts as expired a little before `cooldown_sec` (at most
    REMOTE_CHECK_COOLDOWN_TOLERANCE_SEC, and at most a tenth of the cooldown).

    Args:
        last_checked_iso: When the remote source was last asked, as stored in the
            app state (ISO 8601). None means it was never asked.
        now: The current time (timezone aware, UTC).
        cooldown_sec: How long a cached result stays valid.

    Returns:
        True if the remote source has to be asked again.
    """
    if last_checked_iso is None:
        return True
    last_checked = datetime.datetime.fromisoformat(last_checked_iso)
    if last_checked.tzinfo is None:
        last_checked = last_checked.replace(tzinfo=datetime.timezone.utc)
    # total_seconds(), not .seconds: .seconds drops the days, so a check one day
    # and a few seconds ago would count as a few seconds old.
    tolerance = min(REMOTE_CHECK_COOLDOWN_TOLERANCE_SEC, cooldown_sec / 10)
    return (now - last_checked).total_seconds() >= cooldown_sec - tolerance


class DrugDatasetActivationRefused(Exception):
    """A dataset version was not activated, its stored import status changed."""


def count_started_import_attempts(
    dataset_versions: List[DrugDataSetVersion],
) -> Dict[str, int]:
    """Number of started, failed import attempts per release version.

    A failed row without `import_start_datetime_utc` was never started (its source
    files were missing, or a newer release made it obsolete) and does not count.
    An interrupted import counts: it looks the same as an import that ran the
    worker out of memory, and that must not be retried for ever.
    """
    attempts: Dict[str, int] = {}
    for row in dataset_versions:
        if row.import_status == "failed" and row.import_start_datetime_utc is not None:
            attempts[row.dataset_version] = attempts.get(row.dataset_version, 0) + 1
    return attempts


def versions_blocking_update(
    dataset_versions: List[DrugDataSetVersion],
    max_attempts: int,
    ignore_attempt_limit: bool = False,
) -> set[str]:
    """The release versions a remote update must be newer than to be offered.

    These are the versions of all rows that are not failed (queued, running, done),
    plus the versions that failed `max_attempts` times or more, unless
    `ignore_attempt_limit` is set. A release whose imports only failed below the
    limit does not block, so the update check offers it again.
    """
    blocking = {
        row.dataset_version
        for row in dataset_versions
        if row.import_status != "failed"
    }
    if not ignore_attempt_limit:
        blocking |= {
            version
            for version, attempts in count_started_import_attempts(
                dataset_versions
            ).items()
            if attempts >= max_attempts
        }
    return blocking


def newest_failed_release(dataset_versions: List[DrugDataSetVersion]) -> Optional[str]:
    """The newest release whose rows all failed and that is newer than every
    imported (done) release, or None."""
    by_version: Dict[str, List[DrugDataSetVersion]] = {}
    for row in dataset_versions:
        by_version.setdefault(row.dataset_version, []).append(row)
    done_versions = [
        version
        for version, rows in by_version.items()
        if any(r.import_status == "done" for r in rows)
    ]
    highest_done = highest_version(done_versions) if done_versions else None
    candidates = [
        version
        for version, rows in by_version.items()
        if all(r.import_status == "failed" for r in rows)
        and (highest_done is None or is_version_higher(version, highest_done))
    ]
    return highest_version(candidates) if candidates else None


def newer_releases_not_failed(
    dataset_versions: List[DrugDataSetVersion], version: str
) -> List[str]:
    """Releases newer than `version` that have a row which is not failed (queued,
    running or done)."""
    return sorted(
        {
            row.dataset_version
            for row in dataset_versions
            if row.import_status != "failed"
            and is_version_higher(row.dataset_version, version)
        }
    )


def release_waiting_for_retry(
    dataset_versions: List[DrugDataSetVersion], max_attempts: int
) -> Optional[str]:
    """The failed release that will be imported again, or None.

    That is the newest release whose rows all failed, when it is newer than every
    imported release, no newer release is queued or importing, and it failed fewer
    than `max_attempts` started times. Its files must be kept, a retry can import
    them without a new download.
    """
    version = newest_failed_release(dataset_versions)
    if version is None or newer_releases_not_failed(dataset_versions, version):
        return None
    if import_attempts_used_up(dataset_versions, version, max_attempts):
        return None
    return version


def import_attempts_used_up(
    dataset_versions: List[DrugDataSetVersion], version: str, max_attempts: int
) -> bool:
    """True if the release `version` failed `max_attempts` started times or more.

    Counted like the update check does (see `count_started_import_attempts()`).
    Such a release is not tried again automatically.
    """
    return count_started_import_attempts(dataset_versions).get(version, 0) >= max_attempts


def last_worked_on(row: DrugDataSetVersion) -> datetime.datetime:
    """When a dataset version row was last worked on, for "newest attempt first"
    ordering. A row that never started sorts first."""
    moment = row.import_end_datetime_utc or row.import_start_datetime_utc
    if moment is None:
        return datetime.datetime.min
    # SQLite returns naive, PostgreSQL aware timestamps. All are UTC.
    return moment.replace(tzinfo=None)


# Default of `prune_downloaded_releases(keep_newest=...)`: take the number from the config.
_KEEP_FROM_CONFIG: Final = object()


# TODO: define as  Abstract Base Classes to be more of an correct interface
# at the moment its a "stub"-class (for lack of a better word)
class DrugDataSetImporterBase:
    # Importers that can tell market availability apart from the exit date override
    # this. None means: judge availability by market_exit_date alone. Declared on the
    # class, not in __init__, because subclasses here do not call super().__init__().
    market_accessability: Optional[MarketAccessabilityDefinition] = None
    # Searchable attrs_multi_ref fields that hold active substances. The search index
    # keeps them in their own column (LOV display only, no value IDs) and ranks hits
    # found only there after the other dataset hits (custom drugs still come last).
    # Declared on the class for the same reason.
    active_substance_field_names: ClassVar[Tuple[str, ...]] = ()
    # Names of the releases this importer downloads into
    # DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR (matched against the whole name). Old
    # downloads are only deleted when their name matches this or is a dataset
    # version known in the database. Declared on the class for the same reason.
    downloaded_release_name_pattern: ClassVar[Optional[re.Pattern]] = None

    def __init__(self):
        self.dataset_name: str = "Base Example"
        self.dataset_link: Optional[str] = None
        self.api_name: str = "baseexample"
        self.source_dir: Optional[Path] = None
        self.version: str | None = None
        self.capabilities: DrugDataSetImporterCapabilities = (
            DrugDataSetImporterCapabilities(
                can_check_for_remote_updates=False,
                can_be_triggered_for_manual_update=False,
                can_download_remote_updates=False,
            )
        )
        self._ensured_dataset_version: DrugDataSetVersion | None = None

    async def check_for_remote_latest_dataset_version(self) -> str | None:
        """Checks the remote source for the latest available drug dataset version.

        Returns:
            A lexicographically comparable version string (e.g., '2024.01.15'),
            or None if the version could not be determined.
        """
        raise NotImplementedError(
            "This drug module does not support remote dataset updating"
        )

    async def get_versions_blocking_update(
        self, ignore_attempt_limit: bool = False
    ) -> set[str]:
        """The release versions the remote update check must not offer again.

        See `versions_blocking_update()`.
        """
        return versions_blocking_update(
            await self.get_already_imported_datasets(),
            max_attempts=config.DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS,
            ignore_attempt_limit=ignore_attempt_limit,
        )

    async def check_for_remote_dataset_update_available(
        self, ignore_attempt_limit: bool = False
    ) -> str | None:
        """Return the remote release version if it should be downloaded, else None.

        A release counts as available when it is newer than every registered release
        that is queued, running or done. A release whose imports only failed is offered
        again until it reached `DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS` started attempts.

        Args:
            ignore_attempt_limit: Offer a release again even when it reached the
                attempt limit. Only a manual update by an administrator does this.
        """
        blocking_versions = await self.get_versions_blocking_update(
            ignore_attempt_limit=ignore_attempt_limit
        )

        log.debug("CHECK FOR REMOT DRUG DATA UPDATE")
        latest_remote_version_name = (
            await self._check_for_remote_latest_dataset_version_cached()
        )

        log.debug(f"REMOTE VERSION {latest_remote_version_name}")
        if not latest_remote_version_name:
            return None

        if not blocking_versions:
            return latest_remote_version_name
        if is_version_higher(
            latest_remote_version_name, highest_version(blocking_versions)
        ):
            return latest_remote_version_name
        return None

    async def download_remote_dataset_update(
        self, version: str | None = None
    ) -> Self | None:
        """Download (and maybe extract) a remote dataset release.

        Args:
            version: The release to download. When None, the importer asks
                `check_for_remote_dataset_update_available()` first and downloads
                the release it returns. When given, that release is downloaded
                without checking again (the caller has already decided).

        Raises:
            NotImplementedError: The importer cannot download releases.

        Returns:
            The importer with `source_dir` and `version` set to the downloaded
            release, or None if there was nothing to download or the release
            could not be fetched.
        """
        raise NotImplementedError(
            "This drug module does not support remote dataset updating"
        )

    async def generate_drug_data_set_definition(self) -> DrugDataSetVersion:
        return DrugDataSetVersion(
            dataset_version=self.version,
            dataset_source_name=self.dataset_name,
            dataset_link=self.dataset_link,
        )

    async def generate_custom_drug_set_definition(self) -> DrugDataSetVersion:
        return DrugDataSetVersion(
            dataset_version="Custom",
            is_custom_drugs_collection=True,
            dataset_source_name=self.dataset_name,
        )

    async def get_drug_dataset_version(self) -> str:
        # generic way of creating a version string.
        # if there is more effiecient way for a certain dataset like a date in the directory, overwrite this function.
        # if this method is overwritten, the method "is_dataset_imported()" must be adapted as well.
        if self.version is None:
            source_dir_hash = PathContentHasher.md5_dir(self.source_dir)
            epoch_time = int(time.time())
            version_string = f"{epoch_time}_{source_dir_hash}"
            self.version = version_string
        return self.version

    async def was_dataset_version_imported(self) -> DrugDataSetVersion | None:
        # this function is apt to work with method get_drug_dataset_version()
        # if get_drug_dataset_version() is overwriten this method needs to be adpated/overwriten as well.
        epoch_time, source_dir_hash = self.version.split("_")
        imported_datasets = await self.get_already_imported_datasets()
        for imported_dataset in imported_datasets:
            imported_epoch_time, imported_source_dir_hash = (
                imported_dataset.dataset_version.split("_")
            )
            if (
                source_dir_hash == imported_source_dir_hash
                and imported_dataset.import_status in ["running", "done"]
            ):
                return imported_dataset
        return None

    async def get_all_attr_field_definitions(
        self,
    ) -> Dict[
        DrugAttrTypeName,
        List[DrugAttrFieldDefinition] | List[DrugCodeSystem],
    ]:
        return {
            "codes": await self.get_code_definitions(),
            "attrs": await self.get_attr_field_definitions(),
            "attrs_ref": await self.get_attr_ref_field_definitions(),
            "attrs_multi": await self.get_attr_multi_field_definitions(),
            "attrs_multi_ref": await self.get_attr_multi_ref_field_definitions(),
        }

    async def get_attr_field_definitions(
        self, by_name: Optional[str] = None
    ) -> List[DrugAttrFieldDefinition]:
        raise NotImplementedError()

    async def get_attr_ref_field_definitions(
        self, by_name: Optional[str] = None
    ) -> List[DrugAttrFieldDefinition]:
        raise NotImplementedError()

    async def get_attr_multi_field_definitions(
        self, by_name: Optional[str] = None
    ) -> List[DrugAttrFieldDefinition]:
        raise NotImplementedError()

    async def get_attr_multi_ref_field_definitions(
        self, by_name: Optional[str] = None
    ) -> List[DrugAttrFieldDefinition]:
        raise NotImplementedError()

    async def get_code_definitions(
        self, by_id: Optional[str] = None
    ) -> List[DrugCodeSystem]:
        raise NotImplementedError()

    async def get_drug_items(self) -> AsyncIterator[DrugData]:
        raise NotImplementedError()

    async def run_import(self):
        raise NotImplementedError()

    async def source_dir_is_complete(self, path: Path | str | None) -> bool:
        """Tell whether `path` holds a complete copy of a release, ready to import.

        Used to decide whether a queued or failed import can be (re)started from the
        local files or the release has to be downloaded again. Importers that know
        which files they read should override this and check for each of them.
        """
        if not path:
            return False
        path = Path(path)
        return path.is_dir() and any(path.iterdir())

    async def newest_failed_row_with_complete_files(
        self, dataset_versions: List[DrugDataSetVersion], version: str
    ) -> Optional[DrugDataSetVersion]:
        """The newest failed row of release `version` whose `import_path` still holds
        a complete copy of the release (see `source_dir_is_complete()`), or None.

        A retry imports such a release again from these files, without a download.
        """
        failed_rows = sorted(
            (
                row
                for row in dataset_versions
                if row.dataset_version == version and row.import_status == "failed"
            ),
            key=last_worked_on,
            reverse=True,
        )
        for row in failed_rows:
            if row.import_path and await self.source_dir_is_complete(row.import_path):
                return row
        return None

    def updates_automatically(self) -> bool:
        """True if the automatic update runs for this importer and can download
        releases: DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB is on and the importer can
        download remote updates.

        Only then is a release downloaded (and imported) without an administrator.
        """
        return bool(
            config.DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB
            and self.capabilities.can_download_remote_updates
        )

    async def automatic_import_retry_follows(
        self,
        version: str,
        dataset_versions: Optional[List[DrugDataSetVersion]] = None,
    ) -> bool:
        """Tell whether the failed release `version` is imported again without an
        administrator stepping in.

        No retry follows when the release reached `DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS`
        started attempts. Otherwise a retry follows
        - from the local files, when they are still complete and the automatic
          update runs (DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB is on): it calls
          `DrugImportRecovery.schedule_retries()` before every update check,
        - after a new download, when the automatic update can download releases
          (see `updates_automatically()`).
        Then the retry is only a matter of time, for example waiting for
        DRUG_DATA_IMPORT_ALLOWED_HOURS.

        With the automatic update off, only the recovery at the next worker start
        retries from the local files. An interrupted import is retried that way
        right away (the recovery queues the retry while it marks the import as
        failed), any other failed import waits for a restart or an administrator,
        so no retry follows for it.

        The retry itself is scheduled by `DrugImportRecovery.schedule_retries()` and
        the update check, which use the same rules.

        Args:
            version: The failed release.
            dataset_versions: The importer's dataset version rows, as returned by
                `get_already_imported_datasets()`. Loaded when not given.
        """
        if dataset_versions is None:
            dataset_versions = await self.get_already_imported_datasets()
        if import_attempts_used_up(
            dataset_versions, version, config.DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS
        ):
            return False
        if self.updates_automatically():
            return True
        return bool(
            config.DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB
            and await self.newest_failed_row_with_complete_files(
                dataset_versions, version
            )
        )

    async def prune_downloaded_releases(
        self,
        keep_newest: Optional[int] | object = _KEEP_FROM_CONFIG,
        extra_protected_versions: Iterable[str] = (),
        storage_dir: Path | str | None = None,
    ) -> List[Path]:
        """Delete old downloaded releases from DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR.

        Keeps the newest `keep_newest` releases (default:
        DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS, None keeps all) and never deletes:

        - releases that are queued or being imported, and their import paths,
        - a failed release that waits for its retry (see `release_waiting_for_retry()`),
        - the releases in `extra_protected_versions`,
        - DRUG_TABLE_PROVISIONING_SOURCE_DIR,
        - anything that is not a release of this importer (see
          `downloaded_release_name_pattern`) and symlinks.

        Does nothing for importers that can not download releases. Never raises:
        a problem is logged, so it can not fail a download or an import.

        Returns:
            The deleted paths.
        """
        try:
            if not self.capabilities.can_download_remote_updates:
                return []
            if keep_newest is _KEEP_FROM_CONFIG:
                keep_newest = config.DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS
            if keep_newest is None:
                return []
            storage_dir = Path(
                storage_dir or config.DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR
            )
            if not storage_dir.is_dir():
                return []

            rows = await self.get_already_imported_datasets()
            known_versions = {row.dataset_version for row in rows}
            protected_rows = [
                row for row in rows if row.import_status not in ("done", "failed")
            ]
            retry_version = release_waiting_for_retry(
                rows, max_attempts=config.DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS
            )
            if retry_version is not None:
                protected_rows.extend(
                    row for row in rows if row.dataset_version == retry_version
                )
            protected_versions = {row.dataset_version for row in protected_rows}
            protected_versions.update(extra_protected_versions)
            protected_paths = [row.import_path for row in protected_rows if row.import_path]
            if config.DRUG_TABLE_PROVISIONING_SOURCE_DIR:
                protected_paths.append(config.DRUG_TABLE_PROVISIONING_SOURCE_DIR)

            pattern = self.downloaded_release_name_pattern

            def is_release_name(name: str) -> bool:
                return name in known_versions or (
                    pattern is not None and pattern.fullmatch(name) is not None
                )

            to_delete = select_releases_to_delete(
                storage_dir,
                keep_newest=keep_newest,
                is_release_name=is_release_name,
                protected_versions=protected_versions,
                protected_paths=protected_paths,
            )
            if not to_delete:
                return []
            log.info(
                f"Delete {len(to_delete)} old drug data download(s) from `{storage_dir}` "
                f"(keeping the newest {keep_newest} and every release still needed)..."
            )
            # Deleting an unpacked release can take a while. Keep the worker loop free.
            deleted = await asyncio.to_thread(delete_storage_entries, to_delete)
            for path in deleted:
                log.info(f"Deleted old drug data download `{path}`.")
            return deleted
        except Exception:
            log.warning(
                "Cleaning up old drug data downloads failed. Nothing else is affected; "
                "it is tried again after the next download or import.",
                exc_info=True,
            )
            return []

    async def _prune_before_download(self, version: str, storage_dir: Path | str):
        """Make room for the release about to be downloaded.

        Keeps one release less than DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS, so that
        with the new release the configured number is not exceeded.
        """
        keep = config.DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS
        if keep is None:
            return
        await self.prune_downloaded_releases(
            keep_newest=max(keep - 1, 0),
            extra_protected_versions={version},
            storage_dir=storage_dir,
        )

    async def start_import_process(self) -> bool:
        """Import the dataset in `source_dir`.

        Returns False if this dataset version is already imported or being imported
        and the import was skipped. A failed import raises.
        """
        if self.source_dir is None:
            raise ValueError("Importer has no source dir defined.")
        self.version = await self.get_drug_dataset_version()
        dataset_with_same_version_imported = await self.was_dataset_version_imported()
        if dataset_with_same_version_imported is not None:
            log.info(
                f" Dataset '{self.dataset_name}' with version '{self.version}' already imported. Skip drug data import."
            )
            return False
        drug_dataset = await self._ensure_drug_dataset_version()
        drug_custom_dataset = await self._ensure_custom_drug_dataset_version()
        await self.ensure_field_definitions_in_database()
        log.info(f" Start import of '{self.source_dir}'...")
        await self._set_dataset_version_status("running")
        try:
            await self.run_import()
        except Exception as e:
            tb = traceback.format_exc()
            log.error(
                f" Import '{drug_dataset.dataset_source_name}' with version '{drug_dataset.dataset_version}' failed. Error:"
            )
            log.error(tb)
            await self._set_dataset_version_status(status="failed", error=tb)
            log.info("")
            raise e

        await self._finish_import()
        return True

    async def _finish_import(self):
        # Marking the version done and activating it must happen in one transaction.
        # With two commits, a crash in between leaves a complete version that is
        # never activated and, being "done", is never imported again.
        await self.activate_dataset(mark_done=True)

    async def get_currently_activated_dataset(self) -> DrugDataSetVersion | None:
        """The finished and activated dataset version of this importer, None if there is none.

        Same definition as `DrugDataSetVersionCRUD.get_current_active()`, so the export
        schema, custom drugs and the drug search all use the same dataset version.
        """
        async with get_async_session_context() as session:
            result = await session.exec(
                select_current_active_dataset_version(self.dataset_name)
            )
            return result.one_or_none()

    async def activate_dataset(self, mark_done: bool = False) -> DrugDataSetVersion:
        """Make this importer's dataset version the active one and deactivate all others.

        The version is only activated while its stored import status is still the
        expected one: `running` with `mark_done`, else `done`. The check and the
        activation are one statement, so a version that was marked failed in the
        meantime (for example by the recovery of a second background worker, whose
        cleaner then deletes its rows) can never replace the active dataset.

        Args:
            mark_done: Also mark the version as successfully imported, in the same
                transaction as the activation.

        Raises:
            DrugDatasetActivationRefused: The stored status is not the expected one.
                Nothing was changed.
        """
        dataset_version: DrugDataSetVersion = await self._ensure_drug_dataset_version()
        expected_status = "running" if mark_done else "done"
        now = get_now_datetime()
        values = {"current_active": True, "activated_date_datetime_utc": now}
        if mark_done:
            values.update(
                import_status="done", import_error=None, import_end_datetime_utc=now
            )
        async with get_async_session_context() as session:
            result = await session.exec(
                update(DrugDataSetVersion)
                .where(
                    DrugDataSetVersion.id == dataset_version.id,
                    DrugDataSetVersion.import_status == expected_status,
                )
                .values(**values)
            )
            if result.rowcount != 1:
                await session.rollback()
                stored = await session.get(DrugDataSetVersion, dataset_version.id)
                stored_status = stored.import_status if stored else "deleted"
                raise DrugDatasetActivationRefused(
                    f"Drug dataset `{dataset_version.dataset_source_name}` version "
                    f"`{dataset_version.dataset_version}` (id {dataset_version.id}) is not "
                    f"activated: its import status is `{stored_status}`, expected "
                    f"`{expected_status}`. Another background worker probably marked the "
                    "import as failed. MedLog supports exactly one background worker."
                )
            # In theory there is always just one active drug dataset, but for good
            # measure every other active one is deactivated.
            result_other_active_dataset_versions = await session.exec(
                select(DrugDataSetVersion).where(
                    and_(
                        DrugDataSetVersion.id != dataset_version.id,
                        is_(DrugDataSetVersion.is_custom_drugs_collection, False),
                        is_(DrugDataSetVersion.current_active, True),
                    )
                )
            )
            for other_dataset in result_other_active_dataset_versions.all():
                other_dataset.current_active = False
                other_dataset.disabled_date_datetime_utc = now
                log.debug(
                    f"Deactivate drug dataset {other_dataset.dataset_source_name} version: {other_dataset.dataset_version}"
                )
                session.add(other_dataset)
            log.debug(
                f"Activate drug dataset {dataset_version.dataset_source_name} version: {dataset_version.dataset_version}"
            )
            await session.commit()
        for name, value in values.items():
            setattr(dataset_version, name, value)
        return dataset_version

    async def get_already_imported_datasets(
        self,
    ) -> List[DrugDataSetVersion]:
        all_rows = []
        async with get_async_session_context() as session:
            query = (
                select(DrugDataSetVersion)
                .where(
                    and_(
                        DrugDataSetVersion.dataset_source_name == self.dataset_name,
                        DrugDataSetVersion.is_custom_drugs_collection == False,
                    )
                )
                .order_by(DrugDataSetVersion.dataset_version)
            )
            result = await session.exec(query)
            all_rows = result.all()
        return list(all_rows)

    async def _ensure_drug_dataset_version(self) -> DrugDataSetVersion:
        """Return the DrugDataSetVersion of this importer's release. It is created (as
        queued) if there is no row of this release that is queued, running or done.

        Args:
            source_dir (Path): _description_
            version (str): _description_

        Returns:
            DrugDataSetVersion: _description_
        """
        if self._ensured_dataset_version is not None:
            return self._ensured_dataset_version

        source_dir = self.source_dir
        if source_dir is None:
            raise ValueError(
                f"DrugDataSet {self.dataset_name} has no source_dir yet. Was drug data impoerter method `_ensure_drug_dataset_version` called without providing a source_dir."
            )
        version = self.version
        if version is None:
            raise ValueError(
                f"DrugDataSet {self.dataset_name} has not version yet. Was drug data impoerter method `_ensure_drug_dataset_version` called before producing a version string."
            )

        async with get_async_session_context() as session:
            drug_dataset_query = select(DrugDataSetVersion).where(
                and_(
                    DrugDataSetVersion.dataset_source_name == self.dataset_name,
                    DrugDataSetVersion.is_custom_drugs_collection == False,
                    DrugDataSetVersion.dataset_version == version,
                    # A failed row stays as the record of that attempt. A new attempt
                    # at the same release gets a row of its own, so it neither
                    # inherits the partial rows of the failed one nor its status.
                    or_(
                        is_(DrugDataSetVersion.import_status, None),
                        DrugDataSetVersion.import_status != "failed",
                    ),
                )
            )
            drug_dataset_res = await session.exec(drug_dataset_query)
            drug_dataset = drug_dataset_res.one_or_none()
            if drug_dataset is None:
                log.info(" Create dataset version entry...")
                drug_dataset = await self.generate_drug_data_set_definition()

                drug_dataset.import_path = str(Path(source_dir).resolve())
                async with get_async_session_context() as session:
                    session.add(drug_dataset)
                    await session.commit()
            self._ensured_dataset_version = drug_dataset
        return drug_dataset

    async def _ensure_custom_drug_dataset_version(
        self,
    ) -> DrugDataSetVersion:
        """Return a DrugDataSetVersion for custom drug in this drug dataset. Will be created if not allready existent

        Returns:
            DrugDataSetVersion: _description_
        """
        async with get_async_session_context() as session:
            custom_drug_dataset_query = select(DrugDataSetVersion).where(
                and_(
                    DrugDataSetVersion.dataset_source_name == self.dataset_name,
                    DrugDataSetVersion.is_custom_drugs_collection == True,
                )
            )
            custom_drug_dataset_res = await session.exec(custom_drug_dataset_query)
            custom_drug_dataset = custom_drug_dataset_res.one_or_none()
            if custom_drug_dataset is None:
                log.info(
                    f"Register custom drug dataset for drug dataset '{self.dataset_name}'"
                )
                custom_drug_dataset = await self.generate_custom_drug_set_definition()
                custom_drug_dataset.import_start_datetime_utc = get_now_datetime()
                custom_drug_dataset.import_status = "done"
                async with get_async_session_context() as session:
                    session.add(custom_drug_dataset)
                    await session.commit()
        return custom_drug_dataset

    async def ensure_field_definitions_in_database(self):
        """Write the field and code definitions from code into the database.

        Existing rows are overwritten, including fields that were reset to their default in code.
        Runs on every startup (see `prepare_server_start()`) and before each import, so changes to the
        definitions in code (e.g. UI hints like `code_icon`) need no migration or re-import.
        """
        all_attr_defs_by_type = await self.get_all_attr_field_definitions()

        # Separate definitions by type
        attr_defs = [
            d
            for defs in all_attr_defs_by_type.values()
            for d in defs
            if isinstance(d, DrugAttrFieldDefinition)
        ]
        code_defs = [
            d
            for defs in all_attr_defs_by_type.values()
            for d in defs
            if isinstance(d, DrugCodeSystem)
        ]

        async with get_async_session_context() as session:
            update_defs: List[DrugAttrFieldDefinition | DrugCodeSystem] = []
            insert_defs: List[DrugAttrFieldDefinition | DrugCodeSystem] = []

            # Process attribute definitions
            query = select(DrugAttrFieldDefinition).where(
                DrugAttrFieldDefinition.importer_name == self.api_name
            )
            old_attr_defs = (await session.exec(query)).all()
            # log.debug(
            #    f"_ensure_field_definitions_in_database old_attr_defs {old_attr_defs}"
            # )
            for current_def in attr_defs:
                old_def = next(
                    (
                        d
                        for d in old_attr_defs
                        if d.field_name == current_def.field_name
                    ),
                    None,
                )
                if old_def is None:
                    insert_defs.append(current_def)
                    # log.debug(
                    #    f"_ensure_field_definitions_in_database add new def {current_def}"
                    # )
                else:
                    sqlmodel_apply_updates(old_def, current_def, only_set_fields=False)
                    update_defs.append(old_def)

            # Process code definitions
            query = select(DrugCodeSystem).where(
                DrugCodeSystem.importer_name == self.api_name
            )
            old_code_defs = (await session.exec(query)).all()
            for current_def in code_defs:
                old_def = next(
                    (d for d in old_code_defs if d.id == current_def.id),
                    None,
                )
                if old_def is None:
                    insert_defs.append(current_def)
                else:
                    field_updated: bool = sqlmodel_apply_updates(
                        old_def, current_def, only_set_fields=False
                    )
                    if field_updated:
                        update_defs.append(old_def)

            # Insert copies. Importers may hand out the same (e.g. module level) definition
            # objects on every call, once added to a session they would count as persisted.
            session.add_all([type(d)(**d.model_dump()) for d in insert_defs])
            # log.debug(
            #    f"_ensure_field_definitions_in_database update_defs {update_defs}"
            # )
            # log.debug(
            #    f"_ensure_field_definitions_in_database insert_defs {insert_defs}"
            # )
            await session.commit()

    async def _set_dataset_version_status(
        self, status: Literal["queued", "running", "failed", "done"], error: str = None
    ) -> DrugDataSetVersion:
        dataset_version: DrugDataSetVersion = await self._ensure_drug_dataset_version()
        if dataset_version.import_status == status and error is None:
            return dataset_version
        dataset_version.import_status = status
        dataset_version.import_error = error
        if status in ["done", "failed"]:
            dataset_version.import_end_datetime_utc = get_now_datetime()
        elif status == "running":
            dataset_version.import_start_datetime_utc = get_now_datetime()
        async with get_async_session_context() as session:
            session.add(dataset_version)
            await session.commit()
        return dataset_version

    async def generate_drug_dataset_schema(
        self, source_dir: Path, version: str
    ) -> List[DrugAttrFieldDefinition | DrugCodeSystem]:
        all_objs = []
        attr_defs = await self.get_attr_field_definitions()
        all_objs.extend(attr_defs)
        lov_field_objects = await self.get_attr_ref_field_definitions()
        for lov_field_obj in lov_field_objects:
            all_objs.append(lov_field_obj)

        all_objs.extend(await self.get_code_definitions())
        return all_objs

    async def _check_for_remote_latest_dataset_version_cached(self) -> str | None:
        """Returns a version string if new version available

        Raises:
            NotImplementedError: _description_

        Returns:
            str: _description_
        """
        STATE_NAME_LAST_TIME_CHECKED: Final[str] = (
            "LAST_CHECK_DRUG_DATETIME_UTC_UPDATE_AVAILABLE"
        )
        STATE_NAME_CACHED_VALUE: Final[str] = "LAST_CHECK_DRUG_UPDATE_RESULT"
        REMOTE_UPDATE_CHECK_COOLDOWN_TIME_SEC: Final[int] = (
            config.DRUG_IMPORTER_REMOTE_VERSION_CHECK_COOLDOWN_TIME_SEC
        )

        async with get_async_session_context() as session:
            app_state_crud = AppStateCRUD(session=session)
            last_time_checked = await app_state_crud.get(
                key=STATE_NAME_LAST_TIME_CHECKED
            )

            check_result = None
            # The time the check starts, not the time it ends: the cooldown then
            # starts when the next scheduled run does, however long the remote
            # listing takes.
            checked_at = datetime.datetime.now(datetime.timezone.utc)
            if _remote_check_cooldown_expired(
                last_checked_iso=last_time_checked,
                now=checked_at,
                cooldown_sec=REMOTE_UPDATE_CHECK_COOLDOWN_TIME_SEC,
            ):
                log.debug(
                    f"check_for_remote_latest_dataset_version: Start check for remote datadrug set version"
                )
                check_result = await self.check_for_remote_latest_dataset_version()

                await app_state_crud.set(
                    key=STATE_NAME_LAST_TIME_CHECKED,
                    value=checked_at.isoformat(),
                )
                await app_state_crud.set(
                    key=STATE_NAME_CACHED_VALUE,
                    value=check_result,
                )
                log.debug(
                    f"check_for_remote_latest_dataset_version: Finished check for remote datadrug set version: {check_result}"
                )
            else:
                check_result = await app_state_crud.get(key=STATE_NAME_CACHED_VALUE)
                log.debug(
                    f"check_for_remote_latest_dataset_version: Skip check for remote datadrug set version. Return cached value: {check_result}"
                )
            return check_result
