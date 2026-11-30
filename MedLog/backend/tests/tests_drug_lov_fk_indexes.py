"""Indexes for the foreign keys to drug_attr_field_lov_item, and the worker's wait for them (issue #411).

`drug_attr_ref_val` and `drug_attr_multi_ref_val` reference
`drug_attr_field_lov_item` with a composite foreign key that had no index on the
referencing side. On PostgreSQL every deleted LOV item then scans both tables
for the foreign key check, which made removing the LOV items of one dataset
version take hours on a production sized database. Migration e7f8a9b0c1d2 adds
the indexes, the models declare the same ones.

The fix only helps if the indexes exist before anything deletes LOV items. Only
the web server runs the migrations, so the worker now waits until the database
schema is at the migration head before it starts its jobs.

Covered here:

- the models declare the indexes, and every foreign key the drug cleanup deletes
  through (including the ones from issue #331) is backed by an index,
- the session database, which the live server built through the migrations,
  carries them (on SQLite and PostgreSQL, depending on `--db`),
- the migration itself: creates missing indexes, is idempotent, round trips, and
  on PostgreSQL adopts a hand made index with the same columns and rebuilds an
  invalid one,
- PostgreSQL uses the index for the lookup the foreign key check runs,
- the worker's wait for the migration head.
"""

from typing import Dict, List, Optional, Sequence, Tuple
import asyncio
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel

from medlogserver.model.__tables__ import all_tables  # noqa: F401  (registers metadata)
from medlogserver.run_db_migrations import (
    get_db_migration_heads,
    get_known_db_migration_revisions,
)

# the shared throwaway database fixture
from isolated_db import isolated_db  # noqa: F401

BACKEND_DIR = Path(__file__).resolve().parent.parent
MIGRATION_FILE = (
    BACKEND_DIR
    / "medlogserver/db_migrations/versions/e7f8a9b0c1d2_add_lov_item_fk_indexes.py"
)

LOV_FK_COLUMNS = ["drug_dataset_version_fk", "field_name", "value", "importer_name"]
LOV_FK_INDEXES = {
    "drug_attr_ref_val": "ix_drug_attr_ref_val_lov_item_fk",
    "drug_attr_multi_ref_val": "ix_drug_attr_multi_ref_val_lov_item_fk",
}

# Foreign keys that the obsolete drug cleanup and the removal of a dataset
# version's rows delete through. On PostgreSQL each needs an index on the
# referencing columns, otherwise every deleted parent row scans the child table.
# (child table, referenced table)
DELETE_PATH_FOREIGN_KEYS = [
    ("drug_attr_ref_val", "drug_attr_field_lov_item"),
    ("drug_attr_multi_ref_val", "drug_attr_field_lov_item"),
    # issue #331
    ("drug_code", "drug"),
    ("intake", "drug"),
    ("drug", "drug_dataset_version"),
]


# ─────────────────────────────── model, no DB ────────────────────────────────


def test_models_declare_lov_fk_indexes():
    for table_name, index_name in LOV_FK_INDEXES.items():
        table = SQLModel.metadata.tables[table_name]
        indexes = {index.name: index for index in table.indexes}
        assert index_name in indexes, f"{table_name} lacks {index_name}"
        index = indexes[index_name]
        assert [c.name for c in index.columns] == LOV_FK_COLUMNS
        assert not index.unique


def _leading_column_sets(table: sa.Table) -> List[Tuple[str, ...]]:
    column_lists = [[c.name for c in index.columns] for index in table.indexes]
    column_lists.append([c.name for c in table.primary_key.columns])
    return column_lists


@pytest.mark.parametrize(
    "child,parent", DELETE_PATH_FOREIGN_KEYS, ids=[f"{c}->{p}" for c, p in DELETE_PATH_FOREIGN_KEYS]
)
def test_delete_path_foreign_keys_are_indexed(child, parent):
    """Every such foreign key is the leading part of some index or the primary key."""
    table = SQLModel.metadata.tables[child]
    foreign_keys = [
        fk for fk in table.foreign_key_constraints if fk.referred_table.name == parent
    ]
    assert foreign_keys, f"no foreign key {child} -> {parent}"
    for fk in foreign_keys:
        fk_columns = {c.name for c in fk.columns}
        covered = any(
            set(columns[: len(fk_columns)]) == fk_columns
            for columns in _leading_column_sets(table)
        )
        assert covered, f"foreign key {child}{sorted(fk_columns)} -> {parent} has no index"


# ─────────────────────── session DB, built by the migrations ─────────────────


def test_session_database_has_lov_fk_indexes_from_migrations(request):
    """The live server ran `alembic upgrade head` on the session database.

    This is the path every real installation takes (create_all at startup never
    adds indexes to existing tables), so it proves the migration delivers them.
    Runs on whichever backend `--db` selected.
    """
    import os

    async def scenario():
        engine = create_async_engine(os.environ["SQL_DATABASE_URL"], poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                indexes = {
                    table: await conn.run_sync(
                        lambda c, t=table: sa.inspect(c).get_indexes(t)
                    )
                    for table in LOV_FK_INDEXES
                }
                revisions = set(
                    (await conn.execute(sa.text("SELECT version_num FROM alembic_version")))
                    .scalars()
                    .all()
                )
        finally:
            await engine.dispose()
        return indexes, revisions

    indexes, revisions = asyncio.run(scenario())
    assert revisions == get_db_migration_heads()
    for table, index_name in LOV_FK_INDEXES.items():
        by_name = {index["name"]: index for index in indexes[table]}
        assert index_name in by_name, f"{table} lacks {index_name} ({request.config.getoption('--db')})"
        assert list(by_name[index_name]["column_names"]) == LOV_FK_COLUMNS
        same_columns = [
            i for i in indexes[table] if list(i["column_names"]) == LOV_FK_COLUMNS
        ]
        assert len(same_columns) == 1, f"duplicate index on {table}: {same_columns}"


# ───────────────────────────── the migration ─────────────────────────────────


def _load_migration():
    spec = importlib.util.spec_from_file_location("mig_e7f8a9b0c1d2", MIGRATION_FILE)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _run_migration(func_name: str, connection):
    from alembic.runtime.migration import MigrationContext
    from alembic.operations import Operations

    migration = _load_migration()
    migration.op = Operations(MigrationContext.configure(connection))
    getattr(migration, func_name)()


def _sync_engine(db) -> sa.Engine:
    """A sync engine on the isolated database, the way alembic talks to it."""
    url = make_url(db.url)
    if url.drivername.startswith("sqlite"):
        url = url.set(drivername="sqlite")
    # psycopg (3) serves sync and async connections under the same URL
    return sa.create_engine(url, poolclass=NullPool)


def _indexes_with_lov_fk_columns(engine: sa.Engine, table: str) -> Dict[str, Dict]:
    with engine.connect() as conn:
        return {
            index["name"]: index
            for index in sa.inspect(conn).get_indexes(table)
            if list(index["column_names"]) == LOV_FK_COLUMNS
        }


def _drop_lov_fk_indexes(engine: sa.Engine):
    with engine.begin() as conn:
        for index_name in LOV_FK_INDEXES.values():
            conn.execute(sa.text(f"DROP INDEX {index_name}"))


def test_migration_matches_model():
    migration = _load_migration()
    assert migration.down_revision == "d6e7f8a9b0c1"
    assert migration.LOV_ITEM_FK_INDEX_COLUMNS == LOV_FK_COLUMNS
    assert dict((t, n) for n, t in migration.LOV_ITEM_FK_INDEXES) == LOV_FK_INDEXES


def test_migration_creates_missing_indexes_idempotently_and_round_trips(isolated_db):
    engine = _sync_engine(isolated_db)
    try:
        # the schema comes from create_all, so the model already added the indexes:
        # the migration must leave them alone
        with engine.begin() as conn:
            _run_migration("upgrade", conn)
        for table, index_name in LOV_FK_INDEXES.items():
            assert set(_indexes_with_lov_fk_columns(engine, table)) == {index_name}

        # a migrated database before this revision has no such indexes
        _drop_lov_fk_indexes(engine)
        for table in LOV_FK_INDEXES:
            assert _indexes_with_lov_fk_columns(engine, table) == {}
        with engine.begin() as conn:
            _run_migration("upgrade", conn)
        for table, index_name in LOV_FK_INDEXES.items():
            found = _indexes_with_lov_fk_columns(engine, table)
            assert set(found) == {index_name}
            assert not found[index_name]["unique"]

        # a second run changes nothing
        with engine.begin() as conn:
            _run_migration("upgrade", conn)
        for table, index_name in LOV_FK_INDEXES.items():
            assert set(_indexes_with_lov_fk_columns(engine, table)) == {index_name}

        with engine.begin() as conn:
            _run_migration("downgrade", conn)
        for table in LOV_FK_INDEXES:
            assert _indexes_with_lov_fk_columns(engine, table) == {}
        # downgrading a database without them is fine as well
        with engine.begin() as conn:
            _run_migration("downgrade", conn)
    finally:
        engine.dispose()


def _require_postgres(db):
    if not db.is_postgres:
        pytest.skip("PostgreSQL only")


def test_migration_adopts_hand_made_index_on_postgres(isolated_db):
    """An instance recovered by hand may carry these indexes under other names."""
    _require_postgres(isolated_db)
    engine = _sync_engine(isolated_db)
    try:
        _drop_lov_fk_indexes(engine)
        columns = ", ".join(LOV_FK_COLUMNS)
        with engine.begin() as conn:
            conn.execute(sa.text(f"CREATE INDEX tmp_ref_val_lov ON drug_attr_ref_val ({columns})"))
            # a partial index does not cover every row and must not be adopted
            conn.execute(
                sa.text(
                    f"CREATE INDEX tmp_multi_ref_val_partial ON drug_attr_multi_ref_val ({columns}) "
                    "WHERE value IS NOT NULL"
                )
            )
        with engine.begin() as conn:
            _run_migration("upgrade", conn)

        assert set(_indexes_with_lov_fk_columns(engine, "drug_attr_ref_val")) == {
            "ix_drug_attr_ref_val_lov_item_fk"
        }
        assert set(_indexes_with_lov_fk_columns(engine, "drug_attr_multi_ref_val")) == {
            "ix_drug_attr_multi_ref_val_lov_item_fk",
            "tmp_multi_ref_val_partial",
        }
    finally:
        engine.dispose()


def test_migration_rebuilds_invalid_index_on_postgres(isolated_db):
    """An interrupted CREATE INDEX CONCURRENTLY leaves an invalid index behind."""
    _require_postgres(isolated_db)
    engine = _sync_engine(isolated_db)
    index_name = LOV_FK_INDEXES["drug_attr_ref_val"]
    is_valid = sa.text(
        "SELECT ix.indisvalid FROM pg_index ix JOIN pg_class c ON c.oid = ix.indexrelid "
        "WHERE c.relname = :name"
    )
    try:
        with engine.begin() as conn:
            # the test container's user is a superuser, so the catalog can be bent
            conn.execute(
                sa.text(
                    "UPDATE pg_index SET indisvalid = false WHERE indexrelid = "
                    "(SELECT oid FROM pg_class WHERE relname = :name)"
                ),
                {"name": index_name},
            )
        with engine.connect() as conn:
            assert conn.execute(is_valid, {"name": index_name}).scalar() is False
        with engine.begin() as conn:
            _run_migration("upgrade", conn)
        with engine.connect() as conn:
            assert conn.execute(is_valid, {"name": index_name}).scalar() is True
        assert set(_indexes_with_lov_fk_columns(engine, "drug_attr_ref_val")) == {index_name}
    finally:
        engine.dispose()


@pytest.mark.parametrize("table", list(LOV_FK_INDEXES))
def test_postgres_foreign_key_check_lookup_uses_index(isolated_db, table):
    """The query shape PostgreSQL's foreign key trigger runs per deleted LOV item."""
    _require_postgres(isolated_db)
    engine = _sync_engine(isolated_db)
    try:
        with engine.begin() as conn:
            # the table is empty, so steer the planner away from a sequential scan
            # the way a large table would
            conn.execute(sa.text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join(
                conn.execute(
                    sa.text(
                        f"EXPLAIN SELECT 1 FROM ONLY {table} x WHERE "
                        "field_name = 'f' AND value = 'v' AND importer_name = 'i' "
                        "AND drug_dataset_version_fk = '00000000-0000-0000-0000-000000000000' "
                        "FOR KEY SHARE OF x"
                    )
                ).scalars()
            )
    finally:
        engine.dispose()
    assert LOV_FK_INDEXES[table] in plan, plan


# ─────────────────────── worker waits for the migrations ─────────────────────


def _set_schema_revisions(revisions: Optional[Sequence[str]]):
    """Create (or drop, for None) the alembic_version table with these rows."""
    from medlogserver.db._session import get_async_session_context

    async def apply():
        async with get_async_session_context() as session:
            await session.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
            if revisions is not None:
                await session.execute(
                    sa.text(
                        "CREATE TABLE alembic_version "
                        "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
                    )
                )
                for revision in revisions:
                    await session.execute(
                        sa.text("INSERT INTO alembic_version (version_num) VALUES (:v)"),
                        {"v": revision},
                    )
            await session.commit()

    return apply()


def _wait(**kwargs):
    from medlogserver.worker.worker import _wait_for_db_migrations_at_head

    params = {"timeout_sec": 2.0, "poll_interval_sec": 0.05}
    params.update(kwargs)
    return _wait_for_db_migrations_at_head(**params)


def test_known_revisions_include_heads_and_the_index_migration():
    heads = get_db_migration_heads()
    assert len(heads) == 1, f"more than one migration head: {heads}"
    known = get_known_db_migration_revisions()
    assert heads <= known
    assert {"e7f8a9b0c1d2", "d6e7f8a9b0c1"} <= known


def test_worker_wait_returns_when_schema_at_head(isolated_db):
    async def scenario():
        await _set_schema_revisions(sorted(get_db_migration_heads()))
        return await _wait()

    assert asyncio.run(scenario()) is True


def test_worker_wait_blocks_until_migrations_reach_head(isolated_db):
    """A worker starting next to an updated web server waits for its migrations."""
    events: List[str] = []

    async def migrate_later():
        await asyncio.sleep(0.3)
        events.append("migrated")
        await _set_schema_revisions(sorted(get_db_migration_heads()))

    async def wait():
        result = await _wait(timeout_sec=10)
        events.append("worker continues")
        return result

    async def scenario():
        await _set_schema_revisions(["d6e7f8a9b0c1"])
        result, _ = await asyncio.gather(wait(), migrate_later())
        return result

    assert asyncio.run(scenario()) is True
    assert events == ["migrated", "worker continues"]


@pytest.mark.parametrize(
    "revisions", [None, [], ["d6e7f8a9b0c1"]], ids=["no_table", "empty_table", "behind"]
)
def test_worker_wait_times_out_when_migrations_do_not_finish(isolated_db, revisions):
    async def scenario():
        await _set_schema_revisions(revisions)
        await _wait(timeout_sec=0.3)

    with pytest.raises(TimeoutError, match="web server runs the database migrations"):
        asyncio.run(scenario())


def test_worker_wait_does_not_block_on_unknown_newer_revision(isolated_db):
    """A database migrated by a newer MedLog version: waiting can not help."""

    async def scenario():
        await _set_schema_revisions(["ffffffffffff"])
        return await _wait(timeout_sec=10)

    assert asyncio.run(scenario()) is False


def test_datascheme_wait_includes_migration_wait(monkeypatch):
    """The worker startup check waits for the job table, then for the migration head."""
    from medlogserver.worker import worker

    calls: List[str] = []

    async def fake_migration_wait(*args, **kwargs):
        calls.append("migrations")
        raise TimeoutError("still migrating")

    class _Result:
        def one(self):
            return (0,)

    class _Session:
        async def exec(self, statement):
            calls.append("job table")
            return _Result()

    class _SessionContext:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *args):
            return False

    # no default jobs awaited, so the job table check passes at once
    monkeypatch.setattr(
        worker,
        "get_default_file_data",
        lambda path: {"items": [{"medlogserver.model.worker_job.WorkerJobCreate": []}]},
    )
    monkeypatch.setattr(worker, "get_async_session_context", lambda: _SessionContext())
    monkeypatch.setattr(worker, "_wait_for_db_migrations_at_head", fake_migration_wait)

    with pytest.raises(TimeoutError, match="still migrating"):
        asyncio.run(worker._wait_for_datascheme_healthy(timeout_sec=1))
    assert calls == ["job table", "migrations"]
