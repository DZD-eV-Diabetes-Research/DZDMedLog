"""Regression tests for issue #411: an unfinished drug dataset version must never count as active.

A dataset version that is queued, importing or failed has `current_active` NULL. The
old lookups picked "the active version" with `ORDER BY current_active DESC,
dataset_version DESC` and no filter. PostgreSQL sorts NULL first in descending order,
so the newest unfinished version won there: during every import the search, the drug
list and the reference value lists switched to the partial dataset, and after an
interrupted import the search index was built from it and stayed that way. SQLite sorts
NULL last, which is why SQLite only test runs never showed it. When no version was
active at all, both databases fell back to the newest version of any status.

The in-process tests run on the shared `isolated_db` fixture (see `isolated_db.py`),
which includes a scratch PostgreSQL database on `--db=postgres` runs. That variant is
the one that reproduces the production failure, and
`test_legacy_ordering_picks_the_unfinished_version_on_postgres_only` proves the seed
really hits the NULL ordering. The compile tests guard the queries on SQLite only runs.
The last test checks the live server on the session database.
"""

from typing import Any, Dict, List
import asyncio
import datetime
import uuid

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session
from sqlmodel import desc, func, select

from medlogserver.model.__tables__ import all_tables  # noqa: F401  (registers metadata)
from medlogserver.config import Config
from medlogserver.db.drug_data.importers import DRUG_IMPORTERS
from medlogserver.db.drug_data.drug_search.search_module_generic_sql import (
    GenericSQLDrugSearchCache,
    GenericSQLDrugSearchEngine,
    GenericSQLDrugSearchState,
)
from medlogserver.model.drug_data import DrugData, DrugDataSetVersion
from medlogserver.model.drug_data.drug_attr import DrugValRef
from medlogserver.model.drug_data.drug_attr_field_definition import (
    DrugAttrFieldDefinition,
)
from medlogserver.model.drug_data.drug_attr_field_lov_item import DrugAttrFieldLovItem
from medlogserver.model.drug_data.drug_dataset_version import (
    current_active_dataset_version_id_subquery,
    select_current_active_dataset_version,
)

# the shared throwaway database fixture
from isolated_db import isolated_db  # noqa: F401
from utils import req

config = Config()
# The lookups match on the configured importer's dataset name, so the seed has to
# speak whatever importer this test run is configured with.
IMPORTER = config.DRUG_IMPORTER_PLUGIN
DATASET_SOURCE_NAME = DRUG_IMPORTERS[IMPORTER]().dataset_name
REF_FIELD = "issue411_ref"

ACTIVE_DRUG_COUNT = 4
UNFINISHED_DRUG_COUNT = 7
CUSTOM_DRUG_COUNT = 2

UNFINISHED_STATUSES = ["queued", "running", "failed"]


def _version(
    version: str,
    current_active,
    import_status: str,
    custom: bool = False,
) -> DrugDataSetVersion:
    return DrugDataSetVersion(
        id=uuid.uuid4(),
        dataset_version=version,
        dataset_source_name=DATASET_SOURCE_NAME,
        dataset_link=None,
        is_custom_drugs_collection=custom,
        current_active=current_active,
        import_status=import_status,
        import_start_datetime_utc=datetime.datetime.now(datetime.UTC),
    )


async def _seed(session, versions: List[tuple]) -> Dict[str, DrugDataSetVersion]:
    """Create the custom collection plus the given versions, each with drugs and LOV items.

    `versions` holds (key, version, current_active, import_status, drug count).
    Parents are committed before children so the seed works with enforced foreign keys.
    """
    rows = {"custom": _version("custom", False, "done", custom=True)}
    counts = {"custom": CUSTOM_DRUG_COUNT}
    for key, version, current_active, import_status, drug_count in versions:
        rows[key] = _version(version, current_active, import_status)
        counts[key] = drug_count
    session.add_all(rows.values())
    await session.commit()

    session.add(
        DrugAttrFieldDefinition(
            field_name=REF_FIELD,
            field_name_display="Issue 411 reference field",
            importer_name=IMPORTER,
            is_reference_list_field=True,
            is_multi_val_field=False,
            searchable=True,
        )
    )
    await session.commit()

    for key, row in rows.items():
        session.add(
            DrugAttrFieldLovItem(
                field_name=REF_FIELD,
                importer_name=IMPORTER,
                value=f"lov_{key}",
                display=f"LOV of {key}",
                drug_dataset_version_fk=row.id,
            )
        )
    await session.commit()

    drugs = []
    for key, row in rows.items():
        for i in range(counts[key]):
            drug = DrugData(
                id=uuid.uuid4(),
                source_dataset_id=row.id,
                trade_name=f"Issue411 {key} drug {i}",
                is_custom_drug=row.is_custom_drugs_collection,
                custom_drug_notes=None,
            )
            drugs.append((drug, key, row))
            session.add(drug)
    await session.commit()

    for drug, key, row in drugs:
        session.add(
            DrugValRef(
                drug_id=drug.id,
                field_name=REF_FIELD,
                value=f"lov_{key}",
                importer_name=IMPORTER,
                drug_dataset_version_fk=row.id,
            )
        )
    await session.commit()
    return rows


async def _get_current_active() -> DrugDataSetVersion | None:
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD

    async with get_async_session_context() as session:
        async with DrugDataSetVersionCRUD.crud_context(session) as crud:
            return await crud.get_current_active()


async def _visible_drugs() -> tuple:
    """Count and source datasets of the drugs the drug list shows."""
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug import DrugCRUD

    async with get_async_session_context() as session:
        async with DrugCRUD.crud_context(session) as crud:
            count = await crud.count()
            drugs = await crud.list()
    return count, {d.source_dataset_id for d in drugs}


async def _visible_lov_values() -> tuple:
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug_lov_values import DrugAttrFieldLovItemCRUD

    async with get_async_session_context() as session:
        async with DrugAttrFieldLovItemCRUD.crud_context(session) as crud:
            count = await crud.count(field_name=REF_FIELD)
            items = await crud.list(field_name=REF_FIELD)
    return count, {i.value for i in items}


async def _index_state() -> GenericSQLDrugSearchState | None:
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        return (await session.exec(select(GenericSQLDrugSearchState))).one_or_none()


async def _cached_drug_sources() -> Dict[uuid.UUID, int]:
    """Number of search index rows per source dataset version."""
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        rows = await session.exec(
            select(DrugData.source_dataset_id, func.count(GenericSQLDrugSearchCache.id))
            .join(DrugData, DrugData.id == GenericSQLDrugSearchCache.id)
            .group_by(DrugData.source_dataset_id)
        )
        return {source_id: count for source_id, count in rows.all()}


#####
# Query shape (no database needed). These catch a return to an ORDER BY based
# selection even on SQLite only test runs, which can not show the NULL ordering.
#####


def _compile(statement, dialect) -> str:
    return str(statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))


_BOOL_LITERALS = {"postgresql": ("true", "false"), "sqlite": ("1", "0")}


def _assert_active_filter(sql: str, dialect_name: str):
    true, false = _BOOL_LITERALS[dialect_name]
    assert f"drug_dataset_version.current_active IS {true}" in sql, sql
    assert "drug_dataset_version.import_status = 'done'" in sql, sql
    assert f"drug_dataset_version.is_custom_drugs_collection IS {false}" in sql, sql
    # the active version must be selected by filter, never by sorting on the flag
    assert "ORDER BY drug_dataset_version.current_active" not in sql, sql


@pytest.mark.parametrize(
    "dialect", [postgresql.dialect(), sqlite.dialect()], ids=["postgresql", "sqlite"]
)
def test_shared_active_version_queries_filter_instead_of_sorting(dialect):
    _assert_active_filter(
        _compile(select_current_active_dataset_version(DATASET_SOURCE_NAME), dialect),
        dialect.name,
    )
    _assert_active_filter(
        _compile(
            select(DrugData.id).where(
                DrugData.source_dataset_id
                == current_active_dataset_version_id_subquery(DATASET_SOURCE_NAME)
            ),
            dialect,
        ),
        dialect.name,
    )


def test_drug_and_lov_where_clauses_use_the_shared_definition():
    """The drug list and the LOV lists had their own copy of the broken ordering."""
    from medlogserver.db.drug_data.drug import DrugCRUD
    from medlogserver.db.drug_data.drug_lov_values import DrugAttrFieldLovItemCRUD

    async def build():
        drug_query = await DrugCRUD(
            session=None
        ).append_current_and_custom_drugs_dataset_version_where_clause(select(DrugData))
        lov_query = await DrugAttrFieldLovItemCRUD(
            session=None
        ).append_current_dataset_version_where_clause(select(DrugAttrFieldLovItem))
        return drug_query, lov_query

    for query in asyncio.run(build()):
        _assert_active_filter(_compile(query, postgresql.dialect()), "postgresql")


#####
# Isolated database, all backends
#####


def test_legacy_ordering_picks_the_unfinished_version_on_postgres_only(isolated_db):
    """Guards the test setup: on PostgreSQL the seed reproduces the production failure.

    This is the query `get_current_active()` used before the fix. If it ever stops
    picking the unfinished version on the PostgreSQL variant, the other tests here no
    longer prove anything about the NULL ordering.
    """
    from medlogserver.db._session import get_async_session_context

    legacy_query = (
        select(DrugDataSetVersion)
        .where(
            DrugDataSetVersion.dataset_source_name == DATASET_SOURCE_NAME,
            DrugDataSetVersion.is_custom_drugs_collection == False,  # noqa: E712
        )
        .order_by(desc(DrugDataSetVersion.current_active))
        .order_by(desc(DrugDataSetVersion.dataset_version))
        .limit(1)
    )

    async def scenario():
        async with get_async_session_context() as session:
            rows = await _seed(
                session,
                [
                    ("active", "20240101", True, "done", ACTIVE_DRUG_COUNT),
                    ("unfinished", "20250101", None, "running", UNFINISHED_DRUG_COUNT),
                ],
            )
        async with get_async_session_context() as session:
            legacy_pick = (await session.exec(legacy_query)).one()
        expected = rows["unfinished"] if isolated_db.is_postgres else rows["active"]
        assert legacy_pick.id == expected.id
        assert (await _get_current_active()).id == rows["active"].id

    asyncio.run(scenario())


@pytest.mark.parametrize("unfinished_status", UNFINISHED_STATUSES)
def test_unfinished_newer_version_does_not_replace_the_active_one(
    isolated_db, unfinished_status
):
    """While a newer version is queued, importing or failed, everything stays on the old one."""
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            rows = await _seed(
                session,
                [
                    ("old", "20230101", False, "done", 1),
                    ("active", "20240101", True, "done", ACTIVE_DRUG_COUNT),
                    (
                        "unfinished",
                        "20250101",
                        None,
                        unfinished_status,
                        UNFINISHED_DRUG_COUNT,
                    ),
                ],
            )
        active = rows["active"]

        assert (await _get_current_active()).id == active.id

        importer = DRUG_IMPORTERS[IMPORTER]()
        assert (await importer.get_currently_activated_dataset()).id == active.id

        count, sources = await _visible_drugs()
        assert count == ACTIVE_DRUG_COUNT + CUSTOM_DRUG_COUNT
        assert sources == {active.id, rows["custom"].id}

        lov_count, lov_values = await _visible_lov_values()
        assert (lov_count, lov_values) == (1, {"lov_active"})

        engine = GenericSQLDrugSearchEngine()
        await engine.build_index()
        assert await GenericSQLDrugSearchEngine().index_ready() is True
        state = await _index_state()
        assert state.last_index_build_based_on_drug_datasetversion_id == active.id
        assert await _cached_drug_sources() == {
            active.id: ACTIVE_DRUG_COUNT,
            rows["custom"].id: CUSTOM_DRUG_COUNT,
        }

    asyncio.run(scenario())


def test_fresh_instance_with_only_an_unfinished_version_has_no_active_dataset(isolated_db):
    """Before the first import finished there is nothing to search, not a partial dataset."""
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.drug_data.drug_search.search_interface import (
        DrugSearch,
        SearchEngineNotReadyException,
    )

    async def scenario():
        async with get_async_session_context() as session:
            rows = await _seed(
                session,
                [("unfinished", "20250101", None, "running", UNFINISHED_DRUG_COUNT)],
            )

        assert await _get_current_active() is None
        assert await DRUG_IMPORTERS[IMPORTER]().get_currently_activated_dataset() is None

        engine = GenericSQLDrugSearchEngine()
        await engine.build_index(force_rebuild=True)
        state = await _index_state()
        assert state is None or state.last_index_build_at is None
        assert await _cached_drug_sources() == {}
        assert await GenericSQLDrugSearchEngine().index_ready() is False

        async with get_async_session_context() as session:
            search = DrugSearch(session=session)
            with pytest.raises(SearchEngineNotReadyException):
                await search.search(search_term="Issue411")
            assert await DrugSearch(session=session).healthy() is False

        count, sources = await _visible_drugs()
        assert count == CUSTOM_DRUG_COUNT
        assert sources == {rows["custom"].id}
        assert await _visible_lov_values() == (0, set())

    asyncio.run(scenario())


def test_index_built_from_an_unfinished_version_is_rebuilt_from_the_active_one(
    isolated_db,
):
    """The state an affected instance is in: the index was built from the running version."""
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            rows = await _seed(
                session,
                [
                    ("active", "20240101", True, "done", ACTIVE_DRUG_COUNT),
                    ("unfinished", "20250101", None, "running", UNFINISHED_DRUG_COUNT),
                ],
            )
            stuck_at = datetime.datetime.now(datetime.UTC)
            session.add(
                GenericSQLDrugSearchState(
                    index_build_up_in_process=False,
                    last_index_build_at=stuck_at,
                    last_index_build_based_on_drug_datasetversion_id=rows["unfinished"].id,
                    index_item_count=UNFINISHED_DRUG_COUNT,
                )
            )
            await session.commit()

        assert await GenericSQLDrugSearchEngine().index_ready() is False

        await GenericSQLDrugSearchEngine().build_index()

        state = await _index_state()
        assert state.last_index_build_based_on_drug_datasetversion_id == rows["active"].id
        assert await _cached_drug_sources() == {
            rows["active"].id: ACTIVE_DRUG_COUNT,
            rows["custom"].id: CUSTOM_DRUG_COUNT,
        }
        assert await GenericSQLDrugSearchEngine().index_ready() is True

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "current_active,import_status",
    [(None, "running"), (True, "running"), (True, "failed"), (False, "done")],
    ids=["never_activated", "active_but_running", "active_but_failed", "deactivated"],
)
def test_index_guards_reject_a_dataset_version_that_is_not_finished_and_active(
    isolated_db, current_active, import_status
):
    """build_index and index_ready check the version themselves, whatever the lookup returns."""
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            rows = await _seed(
                session,
                [("target", "20250101", current_active, import_status, 3)],
            )
        target = rows["target"]

        engine = GenericSQLDrugSearchEngine()
        # hand the engine the version directly, bypassing get_current_active()
        engine.current_dataset_version = target
        await engine.build_index(force_rebuild=True)
        state = await _index_state()
        assert state is None or state.last_index_build_at is None
        assert await _cached_drug_sources() == {}

        # even an index state that claims to match must not count as ready
        async with get_async_session_context() as session:
            session.add(
                GenericSQLDrugSearchState(
                    last_index_build_at=datetime.datetime.now(datetime.UTC),
                    last_index_build_based_on_drug_datasetversion_id=target.id,
                )
            )
            await session.commit()
        engine = GenericSQLDrugSearchEngine()
        engine.current_dataset_version = target
        assert await engine.index_ready() is False

    asyncio.run(scenario())


def test_finish_import_marks_done_and_activates_in_one_commit(isolated_db):
    """A crash between "done" and "activated" left a complete version that was never used."""
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            rows = await _seed(
                session,
                [
                    ("active", "20240101", True, "done", 1),
                    ("importing", "20250101", None, "running", 1),
                ],
            )
            importing = (
                await session.exec(
                    select(DrugDataSetVersion).where(
                        DrugDataSetVersion.id == rows["importing"].id
                    )
                )
            ).one()
            importing.import_error = "left over from an earlier attempt"
            session.add(importing)
            await session.commit()

        importer = DRUG_IMPORTERS[IMPORTER]()
        importer._ensured_dataset_version = importing

        commits = []

        def count_commit(session):
            commits.append(session)

        event.listen(Session, "after_commit", count_commit)
        try:
            await importer._finish_import()
        finally:
            event.remove(Session, "after_commit", count_commit)
        assert len(commits) == 1

        async with get_async_session_context() as session:
            by_id = {
                row.id: row
                for row in (await session.exec(select(DrugDataSetVersion))).all()
            }
        new = by_id[rows["importing"].id]
        old = by_id[rows["active"].id]
        assert new.import_status == "done"
        assert new.import_error is None
        assert new.import_end_datetime_utc is not None
        assert new.current_active is True
        assert new.activated_date_datetime_utc is not None
        assert old.current_active is False
        assert old.disabled_date_datetime_utc is not None
        # the custom collection is never touched by activation
        assert by_id[rows["custom"].id].current_active is False
        assert by_id[rows["custom"].id].disabled_date_datetime_utc is None

        assert (await _get_current_active()).id == new.id

    asyncio.run(scenario())


def test_exporter_and_search_agree_on_the_active_version_if_two_are_flagged(isolated_db):
    """With more than one active row (should not happen) all callers pick the same one."""
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            rows = await _seed(
                session,
                [
                    ("older", "20240101", True, "done", 1),
                    ("newer", "20250101", True, "done", 1),
                ],
            )
        assert (await _get_current_active()).id == rows["newer"].id
        importer = DRUG_IMPORTERS[IMPORTER]()
        assert (await importer.get_currently_activated_dataset()).id == rows["newer"].id
        _, sources = await _visible_drugs()
        assert sources == {rows["newer"].id, rows["custom"].id}

    asyncio.run(scenario())


#####
# Live server on the session database
#####

LIVE_UNFINISHED_VERSION = "29991231"
LIVE_PARTIAL_DRUG_NAME = "Issue411PartialDrug"
LIVE_REF_FIELD = "dispensingtype"
LIVE_LOV_VALUE = "issue411"


def _live_insert_unfinished_version() -> tuple:
    """Add a running dataset version, newer than everything else, with one drug.

    Status "running" on purpose: nothing in the worker picks up a running version (a
    queued one could be imported by the live worker meanwhile).
    """
    from medlogserver.db._session import get_async_session_context

    async def run():
        async with get_async_session_context() as session:
            version = _version(LIVE_UNFINISHED_VERSION, None, "running")
            version.import_path = "/nonexistent/issue411"
            session.add(version)
            await session.commit()
            lov_item = DrugAttrFieldLovItem(
                field_name=LIVE_REF_FIELD,
                importer_name=IMPORTER,
                value=LIVE_LOV_VALUE,
                display="Issue 411 partial dataset value",
                drug_dataset_version_fk=version.id,
            )
            drug = DrugData(
                id=uuid.uuid4(),
                source_dataset_id=version.id,
                trade_name=LIVE_PARTIAL_DRUG_NAME,
                is_custom_drug=False,
                custom_drug_notes=None,
            )
            session.add_all([lov_item, drug])
            await session.commit()
            return version.id, drug.id

    return asyncio.run(run())


def _live_remove_unfinished_version(version_id: uuid.UUID, drug_id: uuid.UUID, index_state_id):
    from sqlmodel import delete
    from medlogserver.db._session import get_async_session_context

    async def run():
        async with get_async_session_context() as session:
            # Only before the fix could the index have been built from this version.
            state = (await session.exec(select(GenericSQLDrugSearchState))).one_or_none()
            if (
                state is not None
                and state.last_index_build_based_on_drug_datasetversion_id == version_id
            ):
                state.last_index_build_based_on_drug_datasetversion_id = index_state_id
                session.add(state)
                await session.commit()
            # foreign key order matters on PostgreSQL
            await session.exec(
                delete(GenericSQLDrugSearchCache).where(GenericSQLDrugSearchCache.id == drug_id)
            )
            await session.exec(delete(DrugData).where(DrugData.id == drug_id))
            await session.exec(
                delete(DrugAttrFieldLovItem).where(
                    DrugAttrFieldLovItem.drug_dataset_version_fk == version_id
                )
            )
            await session.exec(delete(DrugDataSetVersion).where(DrugDataSetVersion.id == version_id))
            await session.commit()

    asyncio.run(run())


def _live_snapshot() -> Dict[str, Any]:
    active = asyncio.run(_get_current_active())
    state = asyncio.run(_index_state())
    search = req("api/drug/search", method="get", q={"search_term": "Aspirin"})
    refs = req(f"api/drug/field_def/{LIVE_REF_FIELD}/refs", method="get")
    return {
        "active_id": active.id,
        "active_version": active.dataset_version,
        "index_state_id": state.last_index_build_based_on_drug_datasetversion_id,
        "search_total": search["total_count"],
        "refs_total": refs["total_count"],
        "refs_values": {item["value"] for item in refs["items"]},
    }


def test_live_server_keeps_the_active_dataset_while_a_newer_one_is_unfinished():
    """The incident on the live server: search, health and update status ignore the running version."""
    before = _live_snapshot()
    version_id, drug_id = _live_insert_unfinished_version()
    try:
        assert asyncio.run(_get_current_active()).id == before["active_id"]

        # 200, not 425: the index still matches the active version
        search = req("api/drug/search", method="get", q={"search_term": "Aspirin"})
        assert search["total_count"] == before["search_total"]
        partial = req(
            "api/drug/search", method="get", q={"search_term": LIVE_PARTIAL_DRUG_NAME}
        )
        assert partial["total_count"] == 0

        refs = req(f"api/drug/field_def/{LIVE_REF_FIELD}/refs", method="get")
        assert refs["total_count"] == before["refs_total"]
        assert LIVE_LOV_VALUE not in {item["value"] for item in refs["items"]}

        health = req("api/health/report", method="get")
        assert health["drugs_imported"] is True, health
        assert health["drug_search_index_working"] is True, health

        status = req("api/drug/db/update", method="get")
        assert status["current_drug_data_version"] == before["active_version"], status
        assert status["current_drug_data_ready_to_use"] is True, status

        # an index build now (as the worker would do) keeps the active version
        asyncio.run(GenericSQLDrugSearchEngine().build_index())
        state = asyncio.run(_index_state())
        assert state.last_index_build_based_on_drug_datasetversion_id == before["active_id"]
    finally:
        _live_remove_unfinished_version(version_id, drug_id, before["index_state_id"])
