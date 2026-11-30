"""Tests for the drug data download path (issue #411).

Covers:

- The downloader job returns without an error when there is no update or when
  the download delivers nothing, and only then queues no loader job.
- A download with an explicit release does not run the remote update check again.
- The MMI Pharmindex remote version check only looks at `.zip` files and strips
  the suffix (not the characters `.`, `z`, `i`, `p`).
- The MMI download fetches exactly the archive of the requested release and
  stores it with a single `.zip` suffix.
- The first download creates a missing storage directory, parents included, and
  fails with a clear error when it can not.
- The cooldown of the cached remote version check counts whole days.

Most tests need no database. The cached check test uses the isolated database.
"""

import asyncio
import datetime
import os
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest

from medlogserver.model.__tables__ import all_tables  # noqa: F401  (avoids a circular import when run alone)
from medlogserver.db.drug_data.importers import _base as importer_base
from medlogserver.db.drug_data.importers import mmi_pharmindex
from medlogserver.db.drug_data.importers import dummy_drugs
from medlogserver.db.drug_data.importers.mmi_pharmindex import MMIPharmindex1_32
from medlogserver.db.drug_data.importers.dummy_drugs import DummyDrugImporterV1
from medlogserver.db.drug_data.importers._download_storage import (
    DrugDataStorageDirError,
    ensure_storage_dir,
)
from medlogserver.model.drug_data.drug_dataset_version import DrugDataSetVersion
from medlogserver.utils import FTPClient
from medlogserver.worker.tasks.drug_data_update_download import (
    DrugDataUpdateDownloader,
    TaskDrugDataUpdateDownload,
)

from isolated_db import isolated_db  # noqa: F401


MMI_TARGET = "mmiPharmindexR3_20261201MAIN"
MMI_NEWER = "mmiPharmindexR3_20270101MAIN"


class _CallRecorder:
    """Async stand in that records its calls and returns a fixed value."""

    def __init__(self, return_value=None, raises: Exception | None = None):
        self.return_value = return_value
        self.raises = raises
        self.calls: List[tuple] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raises is not None:
            raise self.raises
        return self.return_value


def _must_not_be_called(name: str):
    async def _fail(*args, **kwargs):
        raise AssertionError(f"{name} must not be called")

    return _fail


def _downloader_with(importer) -> DrugDataUpdateDownloader:
    downloader = DrugDataUpdateDownloader.__new__(DrugDataUpdateDownloader)
    downloader.importer_class = type(importer)
    downloader.importer = importer
    return downloader


def _fake_importer(
    *,
    check_result=None,
    download_result=None,
    registered: List[DrugDataSetVersion] | None = None,
):
    importer = SimpleNamespace(
        version=None,
        source_dir=None,
        check_for_remote_dataset_update_available=_CallRecorder(check_result),
        download_remote_dataset_update=_CallRecorder(download_result),
        get_already_imported_datasets=_CallRecorder(registered or []),
        _ensure_drug_dataset_version=_CallRecorder("ensured-row"),
    )
    return importer


def _downloaded_importer(version: str):
    return SimpleNamespace(
        version=version,
        source_dir=Path("/does/not/matter", version),
        _ensure_drug_dataset_version=_CallRecorder("ensured-row"),
        prune_downloaded_releases=_CallRecorder([]),
    )


#####
# DrugDataUpdateDownloader
#####


def test_downloader_returns_false_and_does_not_download_without_update():
    importer = _fake_importer(check_result=None)
    downloader = _downloader_with(importer)

    assert asyncio.run(downloader.download_new_drug_data_update_if_available()) is False
    assert len(importer.check_for_remote_dataset_update_available.calls) == 1
    assert importer.download_remote_dataset_update.calls == []
    assert importer._ensure_drug_dataset_version.calls == []
    # the importer is not replaced by None
    assert downloader.importer is importer


def test_downloader_returns_false_when_download_delivers_nothing():
    importer = _fake_importer(check_result="20251228", download_result=None)
    downloader = _downloader_with(importer)

    # used to raise AttributeError: 'NoneType' object has no attribute 'source_dir'
    assert asyncio.run(downloader.download_new_drug_data_update_if_available()) is False
    assert importer.download_remote_dataset_update.calls == [
        ((), {"version": "20251228"})
    ]
    assert importer._ensure_drug_dataset_version.calls == []
    assert downloader.importer is importer


def test_downloader_registers_downloaded_release():
    downloaded = _downloaded_importer("20251228")
    importer = _fake_importer(check_result="20251228", download_result=downloaded)
    downloader = _downloader_with(importer)

    assert asyncio.run(downloader.download_new_drug_data_update_if_available()) is True
    # the checked version is handed over, so the download does not check again
    assert importer.download_remote_dataset_update.calls == [
        ((), {"version": "20251228"})
    ]
    assert len(downloaded._ensure_drug_dataset_version.calls) == 1
    # old downloads are cleaned up once the new release is registered (queued)
    assert downloaded.prune_downloaded_releases.calls == [((), {})]
    assert downloader.importer is downloaded


def test_downloader_with_explicit_version_skips_the_update_check():
    downloaded = _downloaded_importer("20251228")
    importer = _fake_importer(download_result=downloaded)
    importer.check_for_remote_dataset_update_available = _must_not_be_called(
        "check_for_remote_dataset_update_available"
    )
    downloader = _downloader_with(importer)

    assert (
        asyncio.run(
            downloader.download_new_drug_data_update_if_available(version="20251228")
        )
        is True
    )
    assert importer.download_remote_dataset_update.calls == [
        ((), {"version": "20251228"})
    ]
    assert len(downloaded._ensure_drug_dataset_version.calls) == 1


@pytest.mark.parametrize("status", ["queued", "running", "done"])
def test_downloader_with_explicit_version_skips_registered_release(status: str):
    row = DrugDataSetVersion(
        dataset_version="20251228",
        dataset_source_name="Dummy",
        import_status=status,
    )
    importer = _fake_importer(registered=[row])
    importer.check_for_remote_dataset_update_available = _must_not_be_called(
        "check_for_remote_dataset_update_available"
    )
    downloader = _downloader_with(importer)

    assert (
        asyncio.run(
            downloader.download_new_drug_data_update_if_available(version="20251228")
        )
        is False
    )
    assert importer.download_remote_dataset_update.calls == []


def test_downloader_with_explicit_version_fetches_a_failed_release_again():
    failed_row = DrugDataSetVersion(
        dataset_version="20251228",
        dataset_source_name="Dummy",
        import_status="failed",
    )
    downloaded = _downloaded_importer("20251228")
    importer = _fake_importer(download_result=downloaded, registered=[failed_row])
    downloader = _downloader_with(importer)

    assert (
        asyncio.run(
            downloader.download_new_drug_data_update_if_available(version="20251228")
        )
        is True
    )
    assert len(importer.download_remote_dataset_update.calls) == 1


#####
# TaskDrugDataUpdateDownload
#####


def _run_download_task(monkeypatch, downloaded: bool, task_params=None):
    download_calls = []
    follow_up_calls = []

    def _init(self):
        self.importer = SimpleNamespace(version="20251228")

    async def _download(self, version=None):
        download_calls.append(version)
        return downloaded

    async def _follow_up(self, user_id, parent_job_id):
        follow_up_calls.append((user_id, parent_job_id))

    monkeypatch.setattr(DrugDataUpdateDownloader, "__init__", _init)
    monkeypatch.setattr(
        DrugDataUpdateDownloader, "download_new_drug_data_update_if_available", _download
    )
    monkeypatch.setattr(
        DrugDataUpdateDownloader, "create_follow_up_job_drug_data_loader", _follow_up
    )
    job = SimpleNamespace(id=uuid.uuid4(), user_id=None)
    task = TaskDrugDataUpdateDownload(job=job, task_params=task_params)
    asyncio.run(task.work(**task.task_params))
    return download_calls, follow_up_calls, job


def test_download_task_queues_no_loader_job_without_download(monkeypatch):
    download_calls, follow_up_calls, _ = _run_download_task(
        monkeypatch, downloaded=False
    )
    assert download_calls == [None]
    assert follow_up_calls == []


def test_download_task_queues_loader_job_after_download(monkeypatch):
    download_calls, follow_up_calls, job = _run_download_task(
        monkeypatch, downloaded=True
    )
    assert download_calls == [None]
    assert follow_up_calls == [(None, job.id)]


def test_download_task_passes_version_from_task_params(monkeypatch):
    download_calls, follow_up_calls, job = _run_download_task(
        monkeypatch, downloaded=True, task_params={"version": "20251228"}
    )
    assert download_calls == ["20251228"]
    assert follow_up_calls == [(None, job.id)]


#####
# MMI Pharmindex remote version check and download
#####


class _FakeMmiFtp:
    """Stands in for FTPClient. `download_file` writes a small, flat release zip."""

    host = "ftp.example.invalid"

    def __init__(self, listing: List[FTPClient.RemoteObject]):
        self.listing = listing
        self.listed_dirs: List[str] = []
        self.downloads: List[tuple] = []

    def list_files(self, remote_dir=None):
        self.listed_dirs.append(remote_dir)
        return list(self.listing)

    def download_file(self, remote_path, local_path, callback=None):
        self.downloads.append((Path(remote_path), Path(local_path)))
        with zipfile.ZipFile(local_path, "w") as zip_file:
            zip_file.writestr("PACKAGE.CSV", f"release;{Path(remote_path).name}\n")
            zip_file.writestr("PRODUCT.CSV", "id\n1\n")


def _file(name: str) -> FTPClient.RemoteObject:
    return FTPClient.RemoteObject(name=name, type_="file")


def _dir(name: str) -> FTPClient.RemoteObject:
    return FTPClient.RemoteObject(name=name, type_="dir")


def _mmi_importer_with_ftp(monkeypatch, ftp: _FakeMmiFtp) -> MMIPharmindex1_32:
    importer = MMIPharmindex1_32()
    monkeypatch.setattr(
        importer, "_get_ftp_client_for_remote_drug_data_source", lambda: ftp
    )
    return importer


def test_mmi_remote_version_check_only_counts_zip_files(monkeypatch):
    ftp = _FakeMmiFtp(
        [
            _file(f"{MMI_TARGET}.zip"),
            # with the old `rstrip(".zip")` any other file counted as a version,
            # and "readme.txt" outranked every MMI release name
            _file("readme.txt"),
            _file(f"{MMI_NEWER}.txt"),
            _dir("mmiPharmindexR3_20991231MAIN"),
        ]
    )
    importer = _mmi_importer_with_ftp(monkeypatch, ftp)

    assert asyncio.run(importer.check_for_remote_latest_dataset_version()) == MMI_TARGET
    assert ftp.listed_dirs == [mmi_pharmindex.MMI_REMOTE_DIR]


def test_mmi_remote_version_check_strips_suffix_not_characters(monkeypatch):
    # rstrip(".zip") turned "...20261201p.zip" into "...20261201" and "zip.zip" into ""
    ftp = _FakeMmiFtp([_file("mmiPharmindexR3_20261201p.zip")])
    importer = _mmi_importer_with_ftp(monkeypatch, ftp)
    assert (
        asyncio.run(importer.check_for_remote_latest_dataset_version())
        == "mmiPharmindexR3_20261201p"
    )


def test_mmi_remote_version_check_without_releases(monkeypatch):
    ftp = _FakeMmiFtp([_file("readme.txt"), _dir("archive")])
    importer = _mmi_importer_with_ftp(monkeypatch, ftp)
    assert asyncio.run(importer.check_for_remote_latest_dataset_version()) is None


@pytest.fixture
def mmi_storage_dir(tmp_path, monkeypatch) -> Path:
    storage_dir = tmp_path / "drug_storage"
    monkeypatch.setattr(
        mmi_pharmindex.config,
        "DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR",
        str(storage_dir),
    )
    return storage_dir


@pytest.mark.parametrize("explicit_version", [False, True])
def test_mmi_download_fetches_matching_archive_with_single_suffix(
    monkeypatch, mmi_storage_dir: Path, explicit_version: bool
):
    # the old loop took the LAST .zip of the listing, here the newer release
    ftp = _FakeMmiFtp(
        [
            _file(f"{MMI_TARGET}.zip"),
            _file("readme.txt"),
            _dir("old"),
            _file(f"{MMI_NEWER}.zip"),
        ]
    )
    importer = _mmi_importer_with_ftp(monkeypatch, ftp)
    prune = _CallRecorder([])
    monkeypatch.setattr(importer, "prune_downloaded_releases", prune)
    if explicit_version:
        monkeypatch.setattr(
            importer,
            "check_for_remote_dataset_update_available",
            _must_not_be_called("check_for_remote_dataset_update_available"),
        )
        result = asyncio.run(importer.download_remote_dataset_update(version=MMI_TARGET))
    else:
        check = _CallRecorder(MMI_TARGET)
        monkeypatch.setattr(importer, "check_for_remote_dataset_update_available", check)
        result = asyncio.run(importer.download_remote_dataset_update())
        assert len(check.calls) == 1

    assert result is importer
    # downloaded under a temporary name, renamed when complete
    assert ftp.downloads == [
        (
            Path(mmi_pharmindex.MMI_REMOTE_DIR, f"{MMI_TARGET}.zip"),
            mmi_storage_dir / f"{MMI_TARGET}.zip.part",
        )
    ]
    assert (mmi_storage_dir / f"{MMI_TARGET}.zip").is_file()
    assert not list(mmi_storage_dir.glob("*.zip.zip"))
    assert not list(mmi_storage_dir.glob("*.part"))
    # room was made before the download, keeping the release being fetched
    assert len(prune.calls) == 1
    assert prune.calls[0][1]["extra_protected_versions"] == {MMI_TARGET}
    assert importer.version == MMI_TARGET
    assert Path(importer.source_dir) == mmi_storage_dir / MMI_TARGET
    assert (Path(importer.source_dir) / "PACKAGE.CSV").read_text() == (
        f"release;{MMI_TARGET}.zip\n"
    )


def test_mmi_download_of_unlisted_release_returns_none(
    monkeypatch, mmi_storage_dir: Path
):
    ftp = _FakeMmiFtp([_file(f"{MMI_NEWER}.zip")])
    importer = _mmi_importer_with_ftp(monkeypatch, ftp)

    assert asyncio.run(importer.download_remote_dataset_update(version=MMI_TARGET)) is None
    assert ftp.downloads == []
    assert importer.version is None
    assert importer.source_dir is None


def test_mmi_download_without_update_returns_none(monkeypatch, mmi_storage_dir: Path):
    ftp = _FakeMmiFtp([_file(f"{MMI_TARGET}.zip")])
    importer = _mmi_importer_with_ftp(monkeypatch, ftp)
    monkeypatch.setattr(
        importer, "check_for_remote_dataset_update_available", _CallRecorder(None)
    )

    assert asyncio.run(importer.download_remote_dataset_update()) is None
    assert ftp.downloads == []


def test_mmi_first_download_creates_a_missing_storage_dir_with_its_parents(
    tmp_path, monkeypatch
):
    """A newly configured storage dir does not exist before the first download."""
    storage_dir = tmp_path / "data" / "tmp" / "drugdata"
    monkeypatch.setattr(
        mmi_pharmindex.config, "DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR", str(storage_dir)
    )
    ftp = _FakeMmiFtp([_file(f"{MMI_TARGET}.zip")])
    importer = _mmi_importer_with_ftp(monkeypatch, ftp)
    monkeypatch.setattr(importer, "prune_downloaded_releases", _CallRecorder([]))
    assert not (tmp_path / "data").exists()

    assert asyncio.run(importer.download_remote_dataset_update(version=MMI_TARGET)) is importer

    assert storage_dir.is_dir()
    assert (storage_dir / f"{MMI_TARGET}.zip").is_file()
    assert Path(importer.source_dir) == storage_dir / MMI_TARGET


def test_mmi_download_fails_clearly_when_the_storage_dir_can_not_be_created(
    tmp_path, monkeypatch
):
    blocker = tmp_path / "data"
    blocker.write_text("a file where a directory is expected")
    storage_dir = blocker / "drugdata"
    monkeypatch.setattr(
        mmi_pharmindex.config, "DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR", str(storage_dir)
    )
    ftp = _FakeMmiFtp([_file(f"{MMI_TARGET}.zip")])
    importer = _mmi_importer_with_ftp(monkeypatch, ftp)
    prune = _CallRecorder([])
    monkeypatch.setattr(importer, "prune_downloaded_releases", prune)

    with pytest.raises(DrugDataStorageDirError) as error:
        asyncio.run(importer.download_remote_dataset_update(version=MMI_TARGET))

    message = str(error.value)
    assert str(storage_dir) in message
    assert "DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR" in message
    assert "can not be created" in message
    assert ftp.downloads == []
    assert prune.calls == []


def test_ensure_storage_dir_rejects_a_file(tmp_path):
    a_file = tmp_path / "drugdata"
    a_file.write_text("not a directory")
    with pytest.raises(DrugDataStorageDirError, match="DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR"):
        ensure_storage_dir(a_file)


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root can write to any directory",
)
def test_ensure_storage_dir_rejects_a_directory_it_can_not_write_to(tmp_path):
    read_only = tmp_path / "drugdata"
    read_only.mkdir()
    read_only.chmod(0o555)
    try:
        with pytest.raises(DrugDataStorageDirError, match="not writable"):
            ensure_storage_dir(read_only)
    finally:
        read_only.chmod(0o755)


def test_ensure_storage_dir_keeps_an_existing_dir(tmp_path):
    storage_dir = tmp_path / "drugdata"
    storage_dir.mkdir()
    (storage_dir / "keep.txt").write_text("x")
    assert ensure_storage_dir(str(storage_dir)) == storage_dir
    assert (storage_dir / "keep.txt").read_text() == "x"


#####
# Dummy importer (local provisioning data, no FTP)
#####


@pytest.fixture
def dummy_without_ftp(monkeypatch) -> DummyDrugImporterV1:
    monkeypatch.setattr(dummy_drugs.config, "DRUG_IMPORTER_SOURCE_FTP_HOST", None)
    return DummyDrugImporterV1()


def test_dummy_download_with_explicit_version_skips_the_update_check(
    monkeypatch, dummy_without_ftp: DummyDrugImporterV1
):
    importer = dummy_without_ftp
    monkeypatch.setattr(
        importer,
        "check_for_remote_dataset_update_available",
        _must_not_be_called("check_for_remote_dataset_update_available"),
    )
    result = asyncio.run(importer.download_remote_dataset_update(version="20251228"))
    assert result is importer
    assert importer.version == "20251228"
    assert Path(importer.source_dir) == (
        DummyDrugImporterV1.get_dummy_dataset_base_path() / "20251228"
    )


def test_dummy_download_of_missing_release_returns_none(
    dummy_without_ftp: DummyDrugImporterV1,
):
    importer = dummy_without_ftp
    assert asyncio.run(importer.download_remote_dataset_update(version="19000101")) is None
    assert importer.source_dir is None


#####
# Cooldown of the cached remote version check
#####

_NOW = datetime.datetime(2026, 11, 30, 2, 0, 5, tzinfo=datetime.timezone.utc)


@pytest.mark.parametrize(
    "last_checked, cooldown_sec, expired",
    [
        # the daily auto updater: one day and a few seconds later. `.seconds` gave 5.
        (_NOW - datetime.timedelta(days=1, seconds=5), 3600, True),
        (_NOW - datetime.timedelta(days=3), 3600, True),
        (_NOW - datetime.timedelta(seconds=3601), 3600, True),
        (_NOW - datetime.timedelta(seconds=10), 3600, False),
        # The hourly schedule: the run at the next full hour starts a few seconds
        # less than an hour after the last one stored its time, and must not get
        # the cached answer.
        (_NOW - datetime.timedelta(seconds=3599), 3600, True),
        (_NOW - datetime.timedelta(seconds=3300), 3600, True),
        (_NOW - datetime.timedelta(seconds=3299), 3600, False),
        # a short cooldown keeps a tolerance of a tenth of it
        (_NOW - datetime.timedelta(seconds=53), 60, False),
        (_NOW - datetime.timedelta(seconds=54), 60, True),
        (_NOW - datetime.timedelta(days=1, seconds=5), 2 * 86400, False),
        (None, 3600, True),
    ],
)
def test_remote_check_cooldown_counts_whole_days(last_checked, cooldown_sec, expired):
    last_checked_iso = last_checked.isoformat() if last_checked else None
    assert (
        importer_base._remote_check_cooldown_expired(
            last_checked_iso=last_checked_iso, now=_NOW, cooldown_sec=cooldown_sec
        )
        is expired
    )


def test_remote_check_cooldown_accepts_naive_timestamps():
    last_checked = (_NOW - datetime.timedelta(days=1)).replace(tzinfo=None)
    assert importer_base._remote_check_cooldown_expired(
        last_checked_iso=last_checked.isoformat(), now=_NOW, cooldown_sec=3600
    )


def test_cached_remote_check_asks_again_after_a_day(isolated_db, monkeypatch):
    """The cached check reaches the remote source again one day and a few seconds
    after the last check, which is when the daily auto updater runs."""
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.app_state import AppStateCRUD

    monkeypatch.setattr(
        importer_base.config, "DRUG_IMPORTER_REMOTE_VERSION_CHECK_COOLDOWN_TIME_SEC", 3600
    )
    importer = DummyDrugImporterV1()
    remote_check = _CallRecorder("20991231")
    monkeypatch.setattr(importer, "check_for_remote_latest_dataset_version", remote_check)

    async def _set_state(last_checked: datetime.datetime, cached_value: str):
        async with get_async_session_context() as session:
            app_state_crud = AppStateCRUD(session=session)
            await app_state_crud.set(
                key="LAST_CHECK_DRUG_DATETIME_UTC_UPDATE_AVAILABLE",
                value=last_checked.isoformat(),
            )
            await app_state_crud.set(
                key="LAST_CHECK_DRUG_UPDATE_RESULT", value=cached_value
            )

    now = datetime.datetime.now(datetime.timezone.utc)

    # checked a minute ago: the cached value is used
    asyncio.run(_set_state(now - datetime.timedelta(minutes=1), "20240101"))
    assert (
        asyncio.run(importer._check_for_remote_latest_dataset_version_cached())
        == "20240101"
    )
    assert remote_check.calls == []

    # checked one day and a few seconds ago: the remote source is asked again
    asyncio.run(_set_state(now - datetime.timedelta(days=1, seconds=5), "20240101"))
    assert (
        asyncio.run(importer._check_for_remote_latest_dataset_version_cached())
        == "20991231"
    )
    assert len(remote_check.calls) == 1


def test_cached_remote_check_stores_the_time_it_started(isolated_db, monkeypatch):
    """The next hourly run measures the cooldown from the start of this check.

    A slow remote listing must not push the stored time towards the next run.
    """
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.app_state import AppStateCRUD

    monkeypatch.setattr(
        importer_base.config, "DRUG_IMPORTER_REMOTE_VERSION_CHECK_COOLDOWN_TIME_SEC", 3600
    )
    importer = DummyDrugImporterV1()
    asked_at = []

    async def slow_remote_check():
        asked_at.append(datetime.datetime.now(datetime.timezone.utc))
        return "20991231"

    monkeypatch.setattr(importer, "check_for_remote_latest_dataset_version", slow_remote_check)

    async def _stored_time() -> datetime.datetime:
        async with get_async_session_context() as session:
            value = await AppStateCRUD(session=session).get(
                key="LAST_CHECK_DRUG_DATETIME_UTC_UPDATE_AVAILABLE"
            )
        return datetime.datetime.fromisoformat(value)

    async def _clear():
        async with get_async_session_context() as session:
            await AppStateCRUD(session=session).set(
                key="LAST_CHECK_DRUG_DATETIME_UTC_UPDATE_AVAILABLE",
                value=(
                    datetime.datetime.now(datetime.timezone.utc)
                    - datetime.timedelta(days=2)
                ).isoformat(),
            )

    asyncio.run(_clear())
    assert asyncio.run(importer._check_for_remote_latest_dataset_version_cached()) == "20991231"
    assert len(asked_at) == 1
    assert asyncio.run(_stored_time()) <= asked_at[0]
