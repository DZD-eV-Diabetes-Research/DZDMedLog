"""Files of downloaded drug data releases in DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR.

A downloaded release consists of its archive `<release>.zip` and the directory
`<release>/` it is extracted to. Older MedLog versions saved MMI archives as
`<release>.zip.zip`. While a release is being fetched or extracted, its files
carry a temporary name (`<release>.zip.part`, `<release>.extracting/`), so an
interrupted download or extraction never looks like a complete release.

The helpers here only work on the file system and never touch the database.
Which releases must be kept is decided by the caller
(`DrugDataSetImporterBase.prune_downloaded_releases()`).
"""

from typing import Callable, Dict, Iterable, List, Literal, Optional, Tuple
import functools
import os
import shutil
import zipfile
import zlib
from pathlib import Path

from medlogserver.log import get_logger
from medlogserver.utils import is_version_higher, unzip

log = get_logger(modulename="DRUGIMPORT")

ARCHIVE_SUFFIX = ".zip"
LEGACY_ARCHIVE_SUFFIX = ".zip.zip"
TEMP_DOWNLOAD_SUFFIX = ".zip.part"
TEMP_EXTRACT_SUFFIX = ".extracting"

EntryKind = Literal["dir", "archive", "temp"]


def classify_storage_entry(name: str, is_dir: bool) -> Optional[Tuple[str, EntryKind]]:
    """Tell which release a storage dir entry belongs to, and what it is.

    Returns:
        `(release name, kind)`, or None for a file that is no release archive.
        A directory always gets a release name; the caller decides whether that
        name is one of MedLog's releases.
    """
    if is_dir:
        if name.endswith(TEMP_EXTRACT_SUFFIX):
            return name.removesuffix(TEMP_EXTRACT_SUFFIX), "temp"
        return name, "dir"
    # Longest suffix first, so `X.zip.zip` and `X.zip` both belong to release X.
    if name.endswith(TEMP_DOWNLOAD_SUFFIX):
        return name.removesuffix(TEMP_DOWNLOAD_SUFFIX), "temp"
    if name.endswith(LEGACY_ARCHIVE_SUFFIX):
        return name.removesuffix(LEGACY_ARCHIVE_SUFFIX), "archive"
    if name.endswith(ARCHIVE_SUFFIX):
        return name.removesuffix(ARCHIVE_SUFFIX), "archive"
    return None


def _overlaps(a: Path, b: Path) -> bool:
    """True if the resolved paths are equal or one lies inside the other."""
    return a == b or a in b.parents or b in a.parents


def _compare_versions_newest_first(a: str, b: str) -> int:
    if is_version_higher(a, b):
        return -1
    if is_version_higher(b, a):
        return 1
    # Versions that compare equal (only separators differ): fixed order by name.
    return (a > b) - (a < b)


def select_releases_to_delete(
    storage_dir: Path | str,
    keep_newest: Optional[int],
    is_release_name: Callable[[str], bool],
    protected_versions: Iterable[str] = (),
    protected_paths: Iterable[Path | str] = (),
) -> List[Path]:
    """Pick the storage dir entries of releases that are no longer needed.

    Only direct children of `storage_dir` are looked at. Symlinks, files that are
    no release archive and names for which `is_release_name` is False are never
    selected.

    The entries of a release are kept when the release is one of the
    `keep_newest` newest complete releases (an archive or a directory exists), or
    when it is protected: its name is in `protected_versions`, or one of its
    entries contains, is or lies inside one of `protected_paths`. Every entry of
    any other release is selected. Of a kept release that is not protected, the
    leftovers of an interrupted download or extraction are selected too.

    Nothing is selected when `keep_newest` is None, the storage dir does not
    exist, or the storage dir is (or lies inside) a protected path.
    """
    if keep_newest is None:
        return []
    storage_dir = Path(storage_dir)
    if not storage_dir.is_dir():
        return []
    storage_resolved = storage_dir.resolve()
    resolved_protected_paths = [Path(p).resolve() for p in protected_paths if p]
    if any(
        storage_resolved == p or p in storage_resolved.parents
        for p in resolved_protected_paths
    ):
        return []
    protected_versions = set(protected_versions)

    entries_by_release: Dict[str, List[Tuple[Path, EntryKind]]] = {}
    for entry in storage_dir.iterdir():
        if entry.is_symlink():
            continue
        classified = classify_storage_entry(entry.name, entry.is_dir())
        if classified is None:
            continue
        release, kind = classified
        if not release or not is_release_name(release):
            continue
        entries_by_release.setdefault(release, []).append((entry, kind))

    protected_releases = {
        release
        for release, entries in entries_by_release.items()
        if release in protected_versions
        or any(
            _overlaps(entry.resolve(), protected_path)
            for entry, _ in entries
            for protected_path in resolved_protected_paths
        )
    }
    complete_releases = sorted(
        (
            release
            for release, entries in entries_by_release.items()
            if any(kind != "temp" for _, kind in entries)
        ),
        key=functools.cmp_to_key(_compare_versions_newest_first),
    )
    kept_releases = set(complete_releases[: max(keep_newest, 0)]) | protected_releases

    to_delete: List[Path] = []
    for release, entries in sorted(entries_by_release.items()):
        if release in protected_releases:
            continue
        for entry, kind in entries:
            if release not in kept_releases or kind == "temp":
                to_delete.append(entry)
    return to_delete


def delete_storage_entries(paths: Iterable[Path]) -> List[Path]:
    """Delete files and directory trees. A failure is logged and skipped.

    Symlinks are removed as links, their targets are never touched.

    Returns:
        The paths that were deleted.
    """
    deleted: List[Path] = []
    for path in paths:
        path = Path(path)
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
            deleted.append(path)
        except OSError as error:
            log.warning(f"Could not delete old drug data download `{path}`: {error}")
    return deleted


def release_archive_path(storage_dir: Path | str, version: str) -> Path:
    """Path of the archive of `version` in the storage dir: `<version>.zip`.

    An archive saved by an older MedLog version as `<version>.zip.zip` is renamed
    to `<version>.zip`, so it can be used again instead of being downloaded again.
    When both exist, the old one is deleted.
    """
    storage_dir = Path(storage_dir)
    archive = storage_dir / f"{version}{ARCHIVE_SUFFIX}"
    legacy_archive = storage_dir / f"{version}{LEGACY_ARCHIVE_SUFFIX}"
    if legacy_archive.is_symlink() or not legacy_archive.is_file():
        return archive
    if archive.exists() or archive.is_symlink():
        log.info(
            f"Delete `{legacy_archive}`: the same release is stored as `{archive}`."
        )
        legacy_archive.unlink()
    else:
        log.info(f"Rename drug data archive `{legacy_archive}` to `{archive}`.")
        os.replace(legacy_archive, archive)
    return archive


def _part_path(archive: Path) -> Path:
    return archive.with_name(archive.name + ".part")


def fetch_release_archive(ftp_client, remote_path: Path | str, archive: Path) -> bool:
    """Make sure `archive` holds the release archive, downloading it if needed.

    An existing file that is a zip archive is used as it is. Otherwise the archive
    is downloaded to `<archive>.part` and renamed to `archive` only once the
    download is complete.

    Args:
        ftp_client: An object with `download_file(remote_path, local_path)`, as
            `medlogserver.utils.FTPClient`.

    Returns:
        True if the archive was downloaded, False if an existing one was used.
    """
    archive = Path(archive)
    if archive.is_file() and zipfile.is_zipfile(archive):
        log.info(
            f"Drug data archive `{archive}` was downloaded before. Using it instead of "
            "downloading it again."
        )
        return False
    part = _part_path(archive)
    part.unlink(missing_ok=True)
    log.info(f"Download `{remote_path}` to `{archive}`...")
    try:
        ftp_client.download_file(remote_path=remote_path, local_path=part)
    except BaseException:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(part, archive)
    return True


def _remove_path(path: Path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def extract_release(archive: Path | str, target_dir: Path | str) -> Path:
    """Extract `archive` to `target_dir`, replacing what was there.

    The archive is extracted to `<target_dir>.extracting` first and renamed to
    `target_dir` only when the extraction is complete.

    Returns:
        The directory holding the release files: `target_dir`, or the single top
        level directory inside it when the archive has exactly one.
    """
    target_dir = Path(target_dir)
    temp_dir = target_dir.with_name(target_dir.name + TEMP_EXTRACT_SUFFIX)
    _remove_path(temp_dir)
    try:
        extracted = unzip(zip_path=archive, destination=temp_dir, unwrap_single_dir=True)
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    _remove_path(target_dir)
    os.replace(temp_dir, target_dir)
    return target_dir / extracted.relative_to(temp_dir)


# What extracting a damaged zip archive raises: a bad header or CRC, damaged
# compressed data, or data that ends too early.
_BROKEN_ARCHIVE_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError)


class DrugDataStorageDirError(Exception):
    """DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR can not be created or written to."""


def ensure_storage_dir(storage_dir: Path | str) -> Path:
    """Create the download directory, parents included, if it does not exist yet.

    Raises:
        DrugDataStorageDirError: The directory can not be created, is no
            directory, or the MedLog process can not write to it.
    """
    storage_dir = Path(storage_dir)
    hint = (
        "Create it, or set DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR to a directory "
        "the MedLog process can write to."
    )
    try:
        storage_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise DrugDataStorageDirError(
            f"The drug data download directory `{storage_dir}` "
            f"(DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR) can not be created: {error}. {hint}"
        ) from error
    if not os.access(storage_dir, os.W_OK | os.X_OK):
        raise DrugDataStorageDirError(
            f"The drug data download directory `{storage_dir}` "
            f"(DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR) is not writable for the MedLog "
            f"process. {hint}"
        )
    return storage_dir


class BrokenReleaseArchiveError(Exception):
    """The archive of a release was downloaded completely but can not be extracted.

    Raised by `fetch_and_extract_release()` with the extraction error as its cause.
    A download that breaks off raises the error of the transfer instead.
    """


def fetch_and_extract_release(
    ftp_client, remote_path: Path | str, storage_dir: Path | str, version: str
) -> Path:
    """Fetch the archive of `version` (or use one downloaded before) and extract it.

    The archive is stored as `<storage_dir>/<version>.zip` and extracted to
    `<storage_dir>/<version>/`. When an archive that was downloaded before turns
    out to be broken, it is deleted and downloaded once more.

    Returns:
        The directory holding the release files (see `extract_release()`).

    Raises:
        BrokenReleaseArchiveError: The freshly downloaded archive can not be
            extracted.
        DrugDataStorageDirError: `storage_dir` can not be created or written to.
    """
    storage_dir = ensure_storage_dir(storage_dir)
    archive = release_archive_path(storage_dir, version)
    downloaded = fetch_release_archive(ftp_client, remote_path, archive)
    try:
        return extract_release(archive, storage_dir / version)
    except _BROKEN_ARCHIVE_ERRORS as error:
        if downloaded:
            raise BrokenReleaseArchiveError(
                f"The downloaded drug data archive `{archive}` of release `{version}` "
                f"can not be extracted: {error!r}"
            ) from error
        log.warning(
            f"Drug data archive `{archive}` from an earlier download is broken. "
            "Downloading it again."
        )
        archive.unlink(missing_ok=True)
    fetch_release_archive(ftp_client, remote_path, archive)
    try:
        return extract_release(archive, storage_dir / version)
    except _BROKEN_ARCHIVE_ERRORS as error:
        raise BrokenReleaseArchiveError(
            f"The downloaded drug data archive `{archive}` of release `{version}` "
            f"can not be extracted: {error!r}"
        ) from error
