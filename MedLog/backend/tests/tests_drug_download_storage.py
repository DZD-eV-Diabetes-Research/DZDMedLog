"""Tests for the cleanup of downloaded drug data releases (issue #411).

Downloaded releases (archive plus unpacked directory, about 5.7 GB per MMI
release) used to pile up in DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR for good.
Now MedLog keeps the newest DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS releases and
everything still needed: releases waiting for or in their import, a failed
release waiting for its retry, DRUG_TABLE_PROVISIONING_SOURCE_DIR, and every file
it did not download itself.

Covers:

- the selection rule (`select_releases_to_delete`) on fake storage dirs,
- the deletion, the legacy `<release>.zip.zip` names, the download to a `.part`
  file and the extraction to a `.extracting` dir,
- `prune_downloaded_releases()` with fake dataset version rows, including the
  retry candidate protection,
- where it is called: before a download, after the registration of a download,
  and after a successful import,
- a whole MMI download on the isolated database (SQLite and, with `--db=postgres`,
  PostgreSQL).

Except for that last test, nothing here needs a database.
"""

import asyncio
import datetime
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable, List, Optional

import pytest

from medlogserver.model.__tables__ import all_tables  # noqa: F401  (registers metadata)
from medlogserver.db.drug_data.importers import _base as importer_base
from medlogserver.db.drug_data.importers import _download_storage as storage
from medlogserver.db.drug_data.importers import mmi_pharmindex
from medlogserver.db.drug_data.importers import dummy_drugs
from medlogserver.db.drug_data.importers._base import (
    DrugDataSetImporterCapabilities,
    release_waiting_for_retry,
)
from medlogserver.db.drug_data.importers.dummy_drugs import DummyDrugImporterV1
from medlogserver.db.drug_data.importers.mmi_pharmindex import MMIPharmindex1_32
from medlogserver.model.drug_data.drug_dataset_version import DrugDataSetVersion
from medlogserver.utils import FTPClient
from medlogserver.worker.tasks.drug_data_load import DrugDataLoader
from medlogserver.worker.tasks.drug_data_update_download import (
    DrugDataUpdateDownloader,
)

from isolated_db import isolated_db  # noqa: F401


def _mmi(day: str) -> str:
    return f"mmiPharmindexR3_{day}MAIN"


MMI_0101 = _mmi("20260101")
MMI_0201 = _mmi("20260201")
MMI_0301 = _mmi("20260301")
MMI_0401 = _mmi("20260401")

MMI_PATTERN = MMIPharmindex1_32.downloaded_release_name_pattern


def _is_mmi_release(name: str) -> bool:
    return MMI_PATTERN.fullmatch(name) is not None


#####
# Helpers
#####


def _release(
    storage_dir: Path,
    name: str,
    archive_suffix: Optional[str] = ".zip",
    with_dir: bool = True,
    inner_dir: Optional[str] = None,
) -> Path:
    """A downloaded release: `<name>/PACKAGE.CSV` plus `<name><archive_suffix>`."""
    storage_dir.mkdir(parents=True, exist_ok=True)
    release_dir = storage_dir / name
    if with_dir:
        files_dir = release_dir / inner_dir if inner_dir else release_dir
        files_dir.mkdir(parents=True)
        (files_dir / "PACKAGE.CSV").write_text("id\n1\n")
    if archive_suffix:
        (storage_dir / f"{name}{archive_suffix}").write_bytes(b"archive")
    return release_dir


def _names(storage_dir: Path) -> set[str]:
    return {entry.name for entry in storage_dir.iterdir()}


def _select(storage_dir: Path, keep: Optional[int], **kwargs) -> set[str]:
    kwargs.setdefault("is_release_name", _is_mmi_release)
    return {
        path.name
        for path in storage.select_releases_to_delete(storage_dir, keep, **kwargs)
    }


def _zip_bytes(files: dict, compression=zipfile.ZIP_STORED) -> bytes:
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as zip_file:
        for name, content in files.items():
            zip_file.writestr(name, content)
    return buffer.getvalue()


class _FakeFtp:
    """Stands in for FTPClient. `download_file` writes a release zip."""

    host = "ftp.example.invalid"

    def __init__(
        self,
        listing: Iterable[FTPClient.RemoteObject] = (),
        files: Optional[dict] = None,
        fail_with: Optional[Exception] = None,
    ):
        self.listing = list(listing)
        self.files = files or {"PACKAGE.CSV": "id\n1\n", "PRODUCT.CSV": "id\n1\n"}
        self.fail_with = fail_with
        self.downloads: List[tuple] = []

    def list_files(self, remote_dir=None):
        return list(self.listing)

    def download_file(self, remote_path, local_path, callback=None):
        self.downloads.append((Path(remote_path), Path(local_path)))
        if self.fail_with is not None:
            # an interrupted download leaves a partial file behind
            Path(local_path).write_bytes(b"PK\x03\x04 partial")
            raise self.fail_with
        Path(local_path).write_bytes(_zip_bytes(self.files))


class _CallRecorder:
    def __init__(self, return_value=None, raises: Optional[Exception] = None):
        self.return_value = return_value
        self.raises = raises
        self.calls: List[tuple] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raises is not None:
            raise self.raises
        return self.return_value


def _row(
    version: str,
    status: str,
    import_path: Optional[Path] = None,
    started: bool = True,
    current_active: Optional[bool] = None,
    source_name: str = "MMI Pharmindex",
) -> DrugDataSetVersion:
    return DrugDataSetVersion(
        id=uuid.uuid4(),
        dataset_version=version,
        dataset_source_name=source_name,
        dataset_link=None,
        is_custom_drugs_collection=False,
        current_active=current_active,
        import_status=status,
        import_path=str(import_path) if import_path else None,
        import_start_datetime_utc=(
            datetime.datetime.now(datetime.UTC) if started else None
        ),
    )


@pytest.fixture
def storage_dir(tmp_path, monkeypatch) -> Path:
    """An empty storage dir, configured for the importer base and the importers."""
    storage_dir = tmp_path / "drug_storage"
    storage_dir.mkdir()
    for module in (importer_base, mmi_pharmindex, dummy_drugs):
        monkeypatch.setattr(
            module.config, "DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR", str(storage_dir)
        )
    monkeypatch.setattr(
        importer_base.config,
        "DRUG_TABLE_PROVISIONING_SOURCE_DIR",
        str(tmp_path / "provisioning" / "20241126"),
    )
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS", 2)
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS", 3)
    return storage_dir


def _mmi_with_rows(monkeypatch, rows: List[DrugDataSetVersion]) -> MMIPharmindex1_32:
    importer = MMIPharmindex1_32()
    monkeypatch.setattr(
        importer, "get_already_imported_datasets", _CallRecorder(list(rows))
    )
    return importer


#####
# classify_storage_entry
#####


@pytest.mark.parametrize(
    "name, is_dir, expected",
    [
        (f"{MMI_0101}.zip", False, (MMI_0101, "archive")),
        (f"{MMI_0101}.zip.zip", False, (MMI_0101, "archive")),
        (f"{MMI_0101}.zip.part", False, (MMI_0101, "temp")),
        (MMI_0101, True, (MMI_0101, "dir")),
        (f"{MMI_0101}.extracting", True, (MMI_0101, "temp")),
        ("notes.txt", False, None),
        (MMI_0101, False, None),
        ("backup", True, ("backup", "dir")),
    ],
)
def test_classify_storage_entry(name, is_dir, expected):
    assert storage.classify_storage_entry(name, is_dir) == expected


#####
# select_releases_to_delete
#####


def test_prune_keeps_newest_n(tmp_path):
    storage_dir = tmp_path / "s"
    # the two older ones were saved by an older MedLog version as .zip.zip
    _release(storage_dir, MMI_0101, ".zip.zip")
    _release(storage_dir, MMI_0201, ".zip.zip")
    _release(storage_dir, MMI_0301)
    _release(storage_dir, MMI_0401)

    to_delete = _select(storage_dir, 2)
    assert to_delete == {MMI_0101, f"{MMI_0101}.zip.zip", MMI_0201, f"{MMI_0201}.zip.zip"}

    storage.delete_storage_entries(
        storage.select_releases_to_delete(storage_dir, 2, _is_mmi_release)
    )
    assert _names(storage_dir) == {MMI_0301, f"{MMI_0301}.zip", MMI_0401, f"{MMI_0401}.zip"}


def test_prune_legacy_and_new_suffix_count_as_one_release(tmp_path):
    storage_dir = tmp_path / "s"
    _release(storage_dir, MMI_0101, ".zip.zip")
    (storage_dir / f"{MMI_0101}.zip").write_bytes(b"archive")
    _release(storage_dir, MMI_0201)

    assert _select(storage_dir, 1) == {MMI_0101, f"{MMI_0101}.zip", f"{MMI_0101}.zip.zip"}
    # two releases, not three
    assert _select(storage_dir, 2) == set()


def test_prune_release_with_only_an_archive_or_only_a_dir_counts(tmp_path):
    storage_dir = tmp_path / "s"
    _release(storage_dir, MMI_0101)
    _release(storage_dir, MMI_0201, archive_suffix=None)  # archive deleted by hand
    _release(storage_dir, MMI_0301, with_dir=False)  # extraction not started yet

    assert _select(storage_dir, 2) == {MMI_0101, f"{MMI_0101}.zip"}


def test_prune_never_touches_protected_versions(tmp_path):
    storage_dir = tmp_path / "s"
    _release(storage_dir, MMI_0101)
    _release(storage_dir, MMI_0201)
    (storage_dir / f"{MMI_0101}.zip.part").write_bytes(b"partial")

    assert _select(storage_dir, 0, protected_versions={MMI_0101}) == {
        MMI_0201,
        f"{MMI_0201}.zip",
    }


def test_prune_protected_versions_do_not_use_up_the_kept_number(tmp_path):
    storage_dir = tmp_path / "s"
    for name in (MMI_0101, MMI_0201, MMI_0301):
        _release(storage_dir, name)

    # the newest one plus the protected oldest one
    assert _select(storage_dir, 1, protected_versions={MMI_0101}) == {
        MMI_0201,
        f"{MMI_0201}.zip",
    }


def test_prune_protects_import_path_inside_release(tmp_path):
    storage_dir = tmp_path / "s"
    # an archive with a single top level dir is imported from that inner dir
    _release(storage_dir, MMI_0101, inner_dir="inner")
    _release(storage_dir, MMI_0201)

    assert (
        _select(storage_dir, 0, protected_paths=[storage_dir / MMI_0101 / "inner"])
        == {MMI_0201, f"{MMI_0201}.zip"}
    )


def test_prune_ignores_unrelated_entries_and_symlinks(tmp_path):
    storage_dir = tmp_path / "s"
    _release(storage_dir, MMI_0101)
    _release(storage_dir, MMI_0201)
    (storage_dir / "notes.txt").write_text("hands off")
    (storage_dir / "backup").mkdir()
    (storage_dir / "other.zip").write_bytes(b"not a release")
    (storage_dir / "foo").mkdir()
    outside = tmp_path / "outside" / MMI_0301
    outside.mkdir(parents=True)
    (outside / "PACKAGE.CSV").write_text("id\n")
    # symlinks named like a release, to a release dir and to a dir outside
    (storage_dir / _mmi("20200101")).symlink_to(storage_dir / MMI_0101)
    (storage_dir / MMI_0301).symlink_to(outside)

    to_delete = storage.select_releases_to_delete(storage_dir, 0, _is_mmi_release)
    assert {p.name for p in to_delete} == {
        MMI_0101,
        f"{MMI_0101}.zip",
        MMI_0201,
        f"{MMI_0201}.zip",
    }
    storage.delete_storage_entries(to_delete)
    assert _names(storage_dir) == {
        "notes.txt",
        "backup",
        "other.zip",
        "foo",
        _mmi("20200101"),
        MMI_0301,
    }
    assert (storage_dir / _mmi("20200101")).is_symlink()
    assert (outside / "PACKAGE.CSV").is_file()


def test_prune_deletes_only_names_the_caller_owns(tmp_path):
    storage_dir = tmp_path / "s"
    _release(storage_dir, "known_release")
    _release(storage_dir, "unknown_release")
    _release(storage_dir, MMI_0101)

    assert _select(
        storage_dir,
        0,
        is_release_name=lambda name: name == "known_release" or _is_mmi_release(name),
    ) == {"known_release", "known_release.zip", MMI_0101, f"{MMI_0101}.zip"}


def test_prune_deletes_stale_temp_entries(tmp_path):
    storage_dir = tmp_path / "s"
    _release(storage_dir, MMI_0101)
    _release(storage_dir, MMI_0201)
    (storage_dir / f"{MMI_0201}.zip.part").write_bytes(b"partial")
    (storage_dir / f"{MMI_0201}.extracting").mkdir()
    # a release that never got past its download
    (storage_dir / f"{MMI_0301}.zip.part").write_bytes(b"partial")

    assert _select(storage_dir, 2) == {
        f"{MMI_0201}.zip.part",
        f"{MMI_0201}.extracting",
        f"{MMI_0301}.zip.part",
    }
    # the leftovers of a protected release stay: its download may be running
    assert _select(storage_dir, 2, protected_versions={MMI_0201, MMI_0301}) == set()


def test_prune_provisioning_dir_inside_storage_is_kept(tmp_path):
    storage_dir = tmp_path / "s"
    _release(storage_dir, _mmi("20250101"))
    _release(storage_dir, MMI_0101)
    _release(storage_dir, MMI_0201)

    assert _select(
        storage_dir, 1, protected_paths=[storage_dir / _mmi("20250101")]
    ) == {MMI_0101, f"{MMI_0101}.zip"}


def test_prune_noop_when_storage_is_protected_or_missing(tmp_path):
    storage_dir = tmp_path / "s"
    _release(storage_dir, MMI_0101)
    _release(storage_dir, MMI_0201)

    assert _select(storage_dir, 0, protected_paths=[storage_dir]) == set()
    assert _select(storage_dir, 0, protected_paths=[tmp_path]) == set()
    assert _select(storage_dir, None) == set()
    assert _select(tmp_path / "missing", 0) == set()
    # a symlinked path to the storage dir is recognised as the same dir
    (tmp_path / "link").symlink_to(storage_dir)
    assert _select(storage_dir, 0, protected_paths=[tmp_path / "link"]) == set()


def test_prune_version_order_is_numeric(tmp_path):
    storage_dir = tmp_path / "s"
    for name in ("20241126", "20251228", "v9", "v10"):
        _release(storage_dir, name)

    # "v9" > "v10" as text, but 10 is the newer version
    assert _select(storage_dir, 1, is_release_name=lambda n: n.startswith("v")) == {
        "v9",
        "v9.zip",
    }
    assert _select(
        storage_dir, 1, is_release_name=lambda n: n.isdigit() and len(n) == 8
    ) == {"20241126", "20241126.zip"}


#####
# delete_storage_entries
#####


def test_delete_storage_entries_skips_failures(tmp_path, monkeypatch):
    release_dir = _release(tmp_path, MMI_0101)
    archive = tmp_path / f"{MMI_0101}.zip"
    stuck_dir = _release(tmp_path, MMI_0201, archive_suffix=None)

    real_rmtree = storage.shutil.rmtree

    def _rmtree(path, *args, **kwargs):
        if Path(path) == stuck_dir:
            raise PermissionError("read only")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(storage.shutil, "rmtree", _rmtree)
    deleted = storage.delete_storage_entries([stuck_dir, release_dir, archive])
    assert deleted == [release_dir, archive]
    assert stuck_dir.is_dir()
    assert not release_dir.exists() and not archive.exists()


def test_delete_storage_entries_removes_symlinks_not_their_targets(tmp_path):
    target = _release(tmp_path, MMI_0101)
    link = tmp_path / "link"
    link.symlink_to(target)
    assert storage.delete_storage_entries([link]) == [link]
    assert not link.exists() and not link.is_symlink()
    assert (target / "PACKAGE.CSV").is_file()


#####
# release_archive_path
#####


def test_release_archive_path_migrates_legacy_suffix(tmp_path):
    (tmp_path / f"{MMI_0101}.zip.zip").write_bytes(b"old download")
    archive = storage.release_archive_path(tmp_path, MMI_0101)
    assert archive == tmp_path / f"{MMI_0101}.zip"
    assert archive.read_bytes() == b"old download"
    assert not (tmp_path / f"{MMI_0101}.zip.zip").exists()


def test_release_archive_path_prefers_existing_archive(tmp_path):
    (tmp_path / f"{MMI_0101}.zip.zip").write_bytes(b"old download")
    (tmp_path / f"{MMI_0101}.zip").write_bytes(b"new download")
    archive = storage.release_archive_path(tmp_path, MMI_0101)
    assert archive.read_bytes() == b"new download"
    # the duplicate copy of the same release is gone
    assert not (tmp_path / f"{MMI_0101}.zip.zip").exists()


def test_release_archive_path_without_files(tmp_path):
    assert storage.release_archive_path(tmp_path, MMI_0101) == tmp_path / f"{MMI_0101}.zip"
    assert list(tmp_path.iterdir()) == []


#####
# fetch_release_archive
#####


def test_fetch_release_archive_downloads_to_part_file(tmp_path):
    ftp = _FakeFtp()
    archive = tmp_path / f"{MMI_0101}.zip"
    (tmp_path / f"{MMI_0101}.zip.part").write_bytes(b"left over")

    assert storage.fetch_release_archive(ftp, Path("remote", "x.zip"), archive) is True
    assert ftp.downloads == [(Path("remote", "x.zip"), tmp_path / f"{MMI_0101}.zip.part")]
    assert zipfile.is_zipfile(archive)
    assert not (tmp_path / f"{MMI_0101}.zip.part").exists()


def test_fetch_release_archive_reuses_valid_zip(tmp_path):
    ftp = _FakeFtp()
    archive = tmp_path / f"{MMI_0101}.zip"
    archive.write_bytes(_zip_bytes({"PACKAGE.CSV": "local"}))

    assert storage.fetch_release_archive(ftp, "remote/x.zip", archive) is False
    assert ftp.downloads == []


@pytest.mark.parametrize("content", [b"garbage", _zip_bytes({"A.CSV": "x" * 100})[:40]])
def test_fetch_release_archive_downloads_again_over_broken_file(tmp_path, content):
    ftp = _FakeFtp()
    archive = tmp_path / f"{MMI_0101}.zip"
    archive.write_bytes(content)

    assert storage.fetch_release_archive(ftp, "remote/x.zip", archive) is True
    assert len(ftp.downloads) == 1
    assert zipfile.is_zipfile(archive)


def test_fetch_release_archive_interrupted_download_leaves_no_archive(tmp_path):
    ftp = _FakeFtp(fail_with=ConnectionResetError("connection lost"))
    archive = tmp_path / f"{MMI_0101}.zip"

    with pytest.raises(ConnectionResetError):
        storage.fetch_release_archive(ftp, "remote/x.zip", archive)
    assert list(tmp_path.iterdir()) == []


#####
# extract_release and fetch_and_extract_release
#####


def test_extract_release_is_atomic_and_replaces_old_content(tmp_path):
    archive = tmp_path / "r.zip"
    archive.write_bytes(_zip_bytes({"PACKAGE.CSV": "new", "sub/ITEM.CSV": "item"}))
    target = tmp_path / MMI_0101
    target.mkdir()
    (target / "STALE.CSV").write_text("from an older extraction")
    stale_temp = tmp_path / f"{MMI_0101}.extracting"
    stale_temp.mkdir()
    (stale_temp / "PACKAGE.CSV").write_text("half")

    result = storage.extract_release(archive, target)
    assert result == target
    assert (target / "PACKAGE.CSV").read_text() == "new"
    assert (target / "sub" / "ITEM.CSV").read_text() == "item"
    assert not (target / "STALE.CSV").exists()
    assert not stale_temp.exists()


def test_extract_release_unwraps_a_single_top_level_dir(tmp_path):
    archive = tmp_path / "r.zip"
    archive.write_bytes(_zip_bytes({"inner/PACKAGE.CSV": "x", "inner/ITEM.CSV": "y"}))
    result = storage.extract_release(archive, tmp_path / MMI_0101)
    assert result == tmp_path / MMI_0101 / "inner"
    assert (result / "PACKAGE.CSV").read_text() == "x"


def test_extract_release_failure_keeps_existing_dir(tmp_path):
    archive = tmp_path / "r.zip"
    archive.write_bytes(b"not a zip")
    target = tmp_path / MMI_0101
    target.mkdir()
    (target / "PACKAGE.CSV").write_text("complete")

    with pytest.raises(zipfile.BadZipFile):
        storage.extract_release(archive, target)
    assert (target / "PACKAGE.CSV").read_text() == "complete"
    assert not (tmp_path / f"{MMI_0101}.extracting").exists()


# Text that does not compress much, so its compressed data is long enough to damage.
def _noise(length: int, seed: int = 411) -> str:
    letters = []
    for _ in range(length):
        seed = (seed * 1103515245 + 12345) % 2**31
        letters.append(chr(65 + (seed >> 16) % 26))
    return "".join(letters)


_NOISE = _noise(5000)


def _corrupt_zip_data(path: Path):
    """Damage the compressed data but keep the archive directory intact, so
    `zipfile.is_zipfile` still says yes and only the extraction fails."""
    data = bytearray(path.read_bytes())
    start = data.index(b"PACKAGE.CSV") + len(b"PACKAGE.CSV")
    for i in range(start, start + 40):
        data[i] ^= 0xFF
    path.write_bytes(bytes(data))


def test_fetch_and_extract_downloads_a_broken_reused_archive_again(tmp_path):
    storage_dir = tmp_path / "s"
    storage_dir.mkdir()
    archive = storage_dir / f"{MMI_0101}.zip"
    archive.write_bytes(
        _zip_bytes({"PACKAGE.CSV": _NOISE}, compression=zipfile.ZIP_DEFLATED)
    )
    _corrupt_zip_data(archive)
    assert zipfile.is_zipfile(archive)
    ftp = _FakeFtp()

    result = storage.fetch_and_extract_release(ftp, "remote/x.zip", storage_dir, MMI_0101)
    assert result == storage_dir / MMI_0101
    assert len(ftp.downloads) == 1
    assert (result / "PACKAGE.CSV").read_text() == "id\n1\n"
    assert _names(storage_dir) == {MMI_0101, f"{MMI_0101}.zip"}


def test_fetch_and_extract_reuses_a_legacy_archive(tmp_path):
    storage_dir = tmp_path / "s"
    storage_dir.mkdir()
    (storage_dir / f"{MMI_0101}.zip.zip").write_bytes(_zip_bytes({"PACKAGE.CSV": "old"}))
    ftp = _FakeFtp()

    result = storage.fetch_and_extract_release(ftp, "remote/x.zip", storage_dir, MMI_0101)
    assert ftp.downloads == []
    assert (result / "PACKAGE.CSV").read_text() == "old"
    assert _names(storage_dir) == {MMI_0101, f"{MMI_0101}.zip"}


def test_fetch_and_extract_does_not_retry_a_fresh_broken_download(tmp_path):
    storage_dir = tmp_path / "s"

    class _BrokenFtp(_FakeFtp):
        def download_file(self, remote_path, local_path, callback=None):
            self.downloads.append((Path(remote_path), Path(local_path)))
            Path(local_path).write_bytes(
                _zip_bytes(
                    {"PACKAGE.CSV": _NOISE}, compression=zipfile.ZIP_DEFLATED
                )
            )
            _corrupt_zip_data(Path(local_path))

    ftp = _BrokenFtp()
    with pytest.raises(storage.BrokenReleaseArchiveError) as raised:
        storage.fetch_and_extract_release(ftp, "remote/x.zip", storage_dir, MMI_0101)
    assert isinstance(raised.value.__cause__, storage._BROKEN_ARCHIVE_ERRORS)
    assert len(ftp.downloads) == 1
    assert not (storage_dir / f"{MMI_0101}.extracting").exists()
    assert not (storage_dir / MMI_0101).exists()


#####
# release_waiting_for_retry
#####


def test_release_waiting_for_retry_rules():
    done = _row(MMI_0101, "done", current_active=True)
    failed_once = _row(MMI_0201, "failed")
    assert release_waiting_for_retry([done, failed_once], max_attempts=3) == MMI_0201
    # attempt limit reached
    assert (
        release_waiting_for_retry(
            [done, failed_once, _row(MMI_0201, "failed"), _row(MMI_0201, "failed")],
            max_attempts=3,
        )
        is None
    )
    # never started rows do not count as attempts
    assert (
        release_waiting_for_retry(
            [done, failed_once, _row(MMI_0201, "failed", started=False)],
            max_attempts=2,
        )
        == MMI_0201
    )
    # a newer release is queued
    assert (
        release_waiting_for_retry(
            [done, failed_once, _row(MMI_0301, "queued")], max_attempts=3
        )
        is None
    )
    # a newer release is imported
    assert (
        release_waiting_for_retry([done, failed_once, _row(MMI_0301, "done")], 3) is None
    )
    # older than the imported release
    assert release_waiting_for_retry([_row(MMI_0301, "done"), failed_once], 3) is None
    # the release is queued again already
    assert release_waiting_for_retry([done, failed_once, _row(MMI_0201, "queued")], 3) is None


#####
# prune_downloaded_releases
#####


def test_prune_wrapper_protects_rows_waiting_for_import(storage_dir, monkeypatch):
    for name in (MMI_0101, MMI_0201, MMI_0301, MMI_0401):
        _release(storage_dir, name)
    rows = [
        _row(MMI_0101, "queued", import_path=storage_dir / MMI_0101, started=False),
        _row(MMI_0201, "running", import_path=storage_dir / MMI_0201),
        _row(MMI_0301, "done", import_path=storage_dir / MMI_0301, current_active=True),
        _row(MMI_0401, "done", import_path=storage_dir / MMI_0401, current_active=False),
    ]
    importer = _mmi_with_rows(monkeypatch, rows)

    deleted = asyncio.run(importer.prune_downloaded_releases(keep_newest=0))
    assert {p.name for p in deleted} == {
        MMI_0301,
        f"{MMI_0301}.zip",
        MMI_0401,
        f"{MMI_0401}.zip",
    }
    assert _names(storage_dir) == {MMI_0101, f"{MMI_0101}.zip", MMI_0201, f"{MMI_0201}.zip"}


def test_prune_wrapper_uses_the_configured_number(storage_dir, monkeypatch):
    for name in (MMI_0101, MMI_0201, MMI_0301):
        _release(storage_dir, name)
    rows = [_row(name, "done") for name in (MMI_0101, MMI_0201, MMI_0301)]
    importer = _mmi_with_rows(monkeypatch, rows)

    asyncio.run(importer.prune_downloaded_releases())
    assert _names(storage_dir) == {MMI_0201, f"{MMI_0201}.zip", MMI_0301, f"{MMI_0301}.zip"}

    # None keeps all
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS", None)
    assert asyncio.run(importer.prune_downloaded_releases()) == []
    assert len(_names(storage_dir)) == 4
    # a number given by the caller wins over the config
    asyncio.run(importer.prune_downloaded_releases(keep_newest=1))
    assert _names(storage_dir) == {MMI_0301, f"{MMI_0301}.zip"}


def test_prune_wrapper_protects_the_failed_release_waiting_for_retry(
    storage_dir, monkeypatch
):
    _release(storage_dir, MMI_0101)
    _release(storage_dir, MMI_0201)
    done = _row(MMI_0101, "done", current_active=True, import_path=storage_dir / MMI_0101)
    failed = _row(MMI_0201, "failed", import_path=storage_dir / MMI_0201)
    importer = _mmi_with_rows(monkeypatch, [done, failed])

    # the retry imports these files again, so they are kept even with nothing to keep
    asyncio.run(importer.prune_downloaded_releases(keep_newest=0))
    assert _names(storage_dir) == {MMI_0201, f"{MMI_0201}.zip"}


def test_prune_wrapper_deletes_a_failed_release_that_gave_up(storage_dir, monkeypatch):
    _release(storage_dir, MMI_0101)
    _release(storage_dir, MMI_0201)
    rows = [_row(MMI_0101, "done", current_active=True)] + [
        _row(MMI_0201, "failed", import_path=storage_dir / MMI_0201) for _ in range(3)
    ]
    importer = _mmi_with_rows(monkeypatch, rows)

    asyncio.run(importer.prune_downloaded_releases(keep_newest=0))
    assert _names(storage_dir) == set()


def test_prune_wrapper_protects_import_paths_and_provisioning_dir(
    storage_dir, monkeypatch
):
    for name in (MMI_0101, MMI_0201, MMI_0301):
        _release(storage_dir, name)
    # a queued row whose files lie under another name
    queued = _row(_mmi("20270101"), "queued", import_path=storage_dir / MMI_0101)
    monkeypatch.setattr(
        importer_base.config,
        "DRUG_TABLE_PROVISIONING_SOURCE_DIR",
        str(storage_dir / MMI_0201),
    )
    importer = _mmi_with_rows(monkeypatch, [queued])

    asyncio.run(importer.prune_downloaded_releases(keep_newest=0))
    assert _names(storage_dir) == {MMI_0101, f"{MMI_0101}.zip", MMI_0201, f"{MMI_0201}.zip"}


def test_prune_wrapper_owns_database_known_names_and_its_pattern(storage_dir, monkeypatch):
    _release(storage_dir, "hand_made_release")  # known in the database only
    _release(storage_dir, "20251228")  # a dummy release name, not MMI
    _release(storage_dir, MMI_0101)
    importer = _mmi_with_rows(monkeypatch, [_row("hand_made_release", "done")])

    asyncio.run(importer.prune_downloaded_releases(keep_newest=0))
    assert _names(storage_dir) == {"20251228", "20251228.zip"}


def test_prune_wrapper_extra_protected_versions(storage_dir, monkeypatch):
    _release(storage_dir, MMI_0101)
    _release(storage_dir, MMI_0201)
    importer = _mmi_with_rows(monkeypatch, [])

    asyncio.run(
        importer.prune_downloaded_releases(
            keep_newest=0, extra_protected_versions={MMI_0101}
        )
    )
    assert _names(storage_dir) == {MMI_0101, f"{MMI_0101}.zip"}


def test_prune_wrapper_never_raises(storage_dir, monkeypatch):
    _release(storage_dir, MMI_0101)
    importer = MMIPharmindex1_32()
    monkeypatch.setattr(
        importer,
        "get_already_imported_datasets",
        _CallRecorder(raises=RuntimeError("database gone")),
    )
    assert asyncio.run(importer.prune_downloaded_releases(keep_newest=0)) == []
    assert _names(storage_dir) == {MMI_0101, f"{MMI_0101}.zip"}


def test_prune_wrapper_does_nothing_for_importers_without_downloads(
    storage_dir, monkeypatch
):
    _release(storage_dir, MMI_0101)
    importer = _mmi_with_rows(monkeypatch, [])
    importer.capabilities = DrugDataSetImporterCapabilities(
        can_download_remote_updates=False
    )
    assert asyncio.run(importer.prune_downloaded_releases(keep_newest=0)) == []
    assert _names(storage_dir) == {MMI_0101, f"{MMI_0101}.zip"}


def test_prune_wrapper_with_missing_storage_dir(storage_dir, monkeypatch):
    importer = _mmi_with_rows(monkeypatch, [])
    assert (
        asyncio.run(
            importer.prune_downloaded_releases(
                keep_newest=0, storage_dir=storage_dir / "missing"
            )
        )
        == []
    )


@pytest.mark.parametrize("keep, expected_keep", [(2, 1), (1, 0), (0, 0), (None, None)])
def test_prune_before_download_keeps_one_less(storage_dir, monkeypatch, keep, expected_keep):
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS", keep)
    importer = MMIPharmindex1_32()
    prune = _CallRecorder([])
    monkeypatch.setattr(importer, "prune_downloaded_releases", prune)

    asyncio.run(importer._prune_before_download(MMI_0401, storage_dir))
    if expected_keep is None:
        assert prune.calls == []
    else:
        assert prune.calls == [
            (
                (),
                {
                    "keep_newest": expected_keep,
                    "extra_protected_versions": {MMI_0401},
                    "storage_dir": storage_dir,
                },
            )
        ]


#####
# Where the cleanup runs
#####


def test_dummy_ftp_download_uses_the_storage_helpers(storage_dir, monkeypatch):
    ftp = _FakeFtp(
        listing=[FTPClient.RemoteObject(name="dummy_drugs.zip", type_="file")],
        files={"drugs.csv": "id\n1\n"},
    )
    importer = DummyDrugImporterV1()
    monkeypatch.setattr(importer, "_get_ftp_client_for_remote_drug_data_source", lambda: ftp)
    prune = _CallRecorder([])
    monkeypatch.setattr(importer, "prune_downloaded_releases", prune)
    (storage_dir / "20251228.zip.zip").write_bytes(b"garbage from an old download")

    result = asyncio.run(importer.download_remote_dataset_update(version="20251228"))
    assert result is importer
    assert Path(importer.source_dir) == storage_dir / "20251228"
    assert ftp.downloads == [
        (Path("20251228", "dummy_drugs.zip"), storage_dir / "20251228.zip.part")
    ]
    assert _names(storage_dir) == {"20251228", "20251228.zip"}
    assert prune.calls[0][1]["extra_protected_versions"] == {"20251228"}


def test_loader_prunes_after_a_successful_import_only(monkeypatch):
    for imported in (True, False):
        loader = DrugDataLoader.__new__(DrugDataLoader)
        queued = [_row(MMI_0101, "queued", import_path=Path("/x", MMI_0101))]
        prune = _CallRecorder([])
        start = _CallRecorder(imported)
        loader.importer = SimpleNamespace(
            start_import_process=start,
            prune_downloaded_releases=prune,
            dataset_name="MMI Pharmindex",
        )

        async def _next(queue=queued):
            return queue.pop() if queue else None

        monkeypatch.setattr(loader, "_create_inital_drugdataset_entry_if_needed", _CallRecorder())
        monkeypatch.setattr(loader, "_get_next_queued_drug_data_set", _next)
        monkeypatch.setattr(loader, "_superseded_by", _CallRecorder(None))
        monkeypatch.setattr(loader, "_rebuild_drugsearch_index", _CallRecorder())

        assert asyncio.run(loader.load_new_drug_data_if_available()) is imported
        assert len(start.calls) == 1
        assert len(prune.calls) == (1 if imported else 0)


def test_mmi_update_download_cleans_up_on_the_database(
    isolated_db, storage_dir, monkeypatch
):
    """A whole MMI update download on the isolated database.

    Storage before: two releases from an older MedLog version (`.zip.zip`), the
    imported one, a failed newer one waiting for its retry, and the leftovers of
    an interrupted download of the new release. With one kept release, the cleanup
    before the download keeps no release for its count, so only the retry
    protection keeps the failed one while the new release downloads. The old ones
    go. Once the new release is queued, the failed one is no longer retried and
    the cleanup after the download deletes it.
    """
    from medlogserver.db._session import get_async_session_context

    importer = MMIPharmindex1_32()
    source_name = importer.dataset_name
    rows = [
        _row(MMI_0101, "done", current_active=False, import_path=storage_dir / MMI_0101),
        _row(MMI_0201, "done", current_active=True, import_path=storage_dir / MMI_0201),
        _row(MMI_0301, "failed", import_path=storage_dir / MMI_0301),
    ]
    for row in rows:
        row.dataset_source_name = source_name

    async def _seed():
        async with get_async_session_context() as session:
            for row in rows:
                session.add(row)
            await session.commit()

    asyncio.run(_seed())
    _release(storage_dir, MMI_0101, ".zip.zip")
    _release(storage_dir, MMI_0201, ".zip.zip")
    _release(storage_dir, MMI_0301)
    (storage_dir / f"{MMI_0401}.zip.part").write_bytes(b"interrupted")
    (storage_dir / f"{MMI_0401}.extracting").mkdir()
    (storage_dir / "notes.txt").write_text("not MedLog's")

    ftp = _FakeFtp(
        listing=[
            FTPClient.RemoteObject(name=f"{MMI_0301}.zip", type_="file"),
            FTPClient.RemoteObject(name=f"{MMI_0401}.zip", type_="file"),
        ]
    )
    monkeypatch.setattr(importer, "_get_ftp_client_for_remote_drug_data_source", lambda: ftp)
    monkeypatch.setattr(
        importer, "_check_for_remote_latest_dataset_version_cached", _CallRecorder(MMI_0401)
    )
    seen_at_download = []
    fake_download = ftp.download_file

    def download_file(remote_path, local_path, callback=None):
        seen_at_download.append(_names(storage_dir))
        return fake_download(remote_path, local_path, callback)

    ftp.download_file = download_file
    downloader = DrugDataUpdateDownloader.__new__(DrugDataUpdateDownloader)
    downloader.importer_class = MMIPharmindex1_32
    downloader.importer = importer
    # the cleanup before the download keeps max(1 - 1, 0) = 0 releases for its count
    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS", 1)

    assert asyncio.run(downloader.download_new_drug_data_update_if_available()) is True

    # during the download: only the failed release waiting for its retry is kept
    # (and the leftovers of the interrupted download of the new release)
    assert len(seen_at_download) == 1
    assert {MMI_0301, f"{MMI_0301}.zip"} <= seen_at_download[0]
    assert not {
        MMI_0101,
        f"{MMI_0101}.zip.zip",
        MMI_0201,
        f"{MMI_0201}.zip.zip",
    } & seen_at_download[0]
    # after the download the new release is queued, so the failed one is not
    # retried any more and goes like any other old release
    assert _names(storage_dir) == {MMI_0401, f"{MMI_0401}.zip", "notes.txt"}
    assert [d[1].name for d in ftp.downloads] == [f"{MMI_0401}.zip.part"]
    registered = asyncio.run(importer.get_already_imported_datasets())
    queued = [r for r in registered if r.dataset_version == MMI_0401]
    assert len(queued) == 1 and queued[0].import_status == "queued"
    assert Path(queued[0].import_path) == (storage_dir / MMI_0401).resolve()

    # the new release is imported and active, the cleanup keeps it
    async def _finish_import():
        async with get_async_session_context() as session:
            for row in registered:
                if row.dataset_version == MMI_0401:
                    row.import_status = "done"
                    row.current_active = True
                elif row.dataset_version == MMI_0201:
                    row.current_active = False
                session.add(row)
            await session.commit()

    asyncio.run(_finish_import())
    asyncio.run(importer.prune_downloaded_releases())
    assert _names(storage_dir) == {MMI_0401, f"{MMI_0401}.zip", "notes.txt"}


def test_broken_release_archive_counts_as_an_import_attempt(
    isolated_db, storage_dir, monkeypatch
):
    """A release whose archive on the server can not be extracted.

    Without a record of the failure the update check offered the release at every
    run, and every run downloaded it again, until the source replaced the archive.
    Each broken download is recorded as a failed attempt now, so the automatic
    update stops at DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS. A manual update still tries.
    """
    from medlogserver.db._session import get_async_session_context

    monkeypatch.setattr(importer_base.config, "DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS", 2)
    importer = MMIPharmindex1_32()
    active = _row(MMI_0201, "done", current_active=True)
    active.dataset_source_name = importer.dataset_name

    async def _seed():
        async with get_async_session_context() as session:
            session.add(active)
            await session.commit()

    asyncio.run(_seed())

    class _BrokenFtp(_FakeFtp):
        def download_file(self, remote_path, local_path, callback=None):
            self.downloads.append((Path(remote_path), Path(local_path)))
            Path(local_path).write_bytes(
                _zip_bytes({"PACKAGE.CSV": _NOISE}, compression=zipfile.ZIP_DEFLATED)
            )
            _corrupt_zip_data(Path(local_path))

    ftp = _BrokenFtp(listing=[FTPClient.RemoteObject(name=f"{MMI_0301}.zip", type_="file")])
    monkeypatch.setattr(importer, "_get_ftp_client_for_remote_drug_data_source", lambda: ftp)
    monkeypatch.setattr(
        importer, "_check_for_remote_latest_dataset_version_cached", _CallRecorder(MMI_0301)
    )
    downloader = DrugDataUpdateDownloader.__new__(DrugDataUpdateDownloader)
    downloader.importer_class = MMIPharmindex1_32
    downloader.importer = importer

    for attempt in (1, 2):
        assert asyncio.run(importer.check_for_remote_dataset_update_available()) == MMI_0301
        with pytest.raises(storage.BrokenReleaseArchiveError):
            asyncio.run(downloader.download_new_drug_data_update_if_available())
        rows = [
            r
            for r in asyncio.run(importer.get_already_imported_datasets())
            if r.dataset_version == MMI_0301
        ]
        assert len(rows) == attempt
        assert all(r.import_status == "failed" for r in rows)
        assert all(r.import_start_datetime_utc is not None for r in rows)
        assert all(r.cleaned_date_datetime_utc is not None for r in rows)
        assert all(r.current_active is None for r in rows)
        assert all("can not be extracted" in r.import_error for r in rows)
    assert len(ftp.downloads) == 2

    # the automatic update gives up, a manual update tries again
    assert asyncio.run(importer.check_for_remote_dataset_update_available()) is None
    assert (
        asyncio.run(
            importer.check_for_remote_dataset_update_available(ignore_attempt_limit=True)
        )
        == MMI_0301
    )
    # the active dataset is untouched
    current = asyncio.run(importer.get_currently_activated_dataset())
    assert current.id == active.id


@pytest.mark.parametrize(
    "env_value, expected",
    [("null", None), ("NULL", None), (" none ", None), ("0", 0), ("3", 3)],
)
def test_keep_downloaded_datasets_accepts_null_from_the_environment(
    monkeypatch, env_value, expected
):
    """The documented value `null` (keep every download) must not stop the start."""
    from medlogserver.config import Config

    monkeypatch.setenv("DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS", env_value)
    assert Config().DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS == expected


@pytest.mark.parametrize("env_value", ["", "-1", "two"])
def test_keep_downloaded_datasets_rejects_other_values(monkeypatch, env_value):
    from pydantic import ValidationError

    from medlogserver.config import Config

    monkeypatch.setenv("DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS", env_value)
    with pytest.raises(ValidationError):
        Config()
