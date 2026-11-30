"""A throwaway MedLog database per test, wired into the db layer.

Most backend tests talk to the live session database through the API. Tests that
drive db or worker code in-process and need a known, empty schema use the
`isolated_db` fixture from this module instead. It never touches the session
database, which the live server and worker share.

The fixture runs each test once per backend:

- `sqlite_fk_off`: SQLite with `PRAGMA foreign_keys` off, the way SQLite
  deployments actually run. Only explicit deletes remove child rows here.
- `sqlite_fk_on`: SQLite with foreign keys enforced, which catches a wrong delete
  order the way PostgreSQL would.
- `postgres`: a scratch database in the PostgreSQL test container, only when the
  run uses `--db=postgres`. This is the only variant with PostgreSQL semantics
  (NULL ordering, deferrable constraints, the real SQL dialect of the search
  index build). It is skipped on `--db=sqlite` runs.

Usage in a test module:

    from isolated_db import isolated_db  # noqa: F401

    def test_something(isolated_db):
        if isolated_db.is_postgres: ...

`isolated_database()` is the same thing as a context manager, for fixtures that
need other parameters.
"""

from dataclasses import dataclass
from typing import Iterator, Literal
import asyncio
import contextlib
import os
import sys
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel, create_engine
from sqlmodel.ext.asyncio.session import AsyncSession

# Register every table on SQLModel.metadata before create_all. The search cache
# tables live in the db package, not in the model package.
from medlogserver.model.__tables__ import all_tables  # noqa: F401
from medlogserver.db.drug_data.drug_search import search_module_generic_sql  # noqa: F401
from medlogserver.config import Config

IsolatedDbKind = Literal["sqlite_fk_off", "sqlite_fk_on", "postgres"]
ISOLATED_DB_KINDS: tuple = ("sqlite_fk_off", "sqlite_fk_on", "postgres")

# scratch databases are created next to the session database in the test
# container and named with this prefix, so leftovers are easy to spot
_PG_SCRATCH_DB_PREFIX = "medlog_iso_"


@dataclass
class IsolatedDb:
    kind: str
    # async URL the db layer was pointed at
    url: str
    engine: AsyncEngine

    @property
    def is_postgres(self) -> bool:
        return self.kind == "postgres"

    @property
    def fk_enforced(self) -> bool:
        # PostgreSQL always enforces foreign keys
        return self.kind != "sqlite_fk_off"


def _patch_db_layer(monkeypatch, engine: AsyncEngine, url: str):
    """Point every place that reads the database URL or engine at `engine`."""
    from medlogserver.db import _session

    monkeypatch.setattr(_session, "_db_engine", engine)
    monkeypatch.setattr(
        _session,
        "_async_session_factory",
        sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False),
    )
    # _get_engine()/_get_session_factory() rebuild their globals whenever
    # _engine_pid does not match the current process. Pinning it to this process
    # is what keeps them from throwing our objects away and reconnecting to the
    # session database named in the config.
    monkeypatch.setattr(_session, "_engine_pid", os.getpid())

    # Several modules decide their SQL dialect from their own module level
    # `config = Config()` (the search index build, the MMI importer, ...). The
    # session config names the session database, which may be another backend
    # than this one. monkeypatch undoes all of this when the test ends.
    patched_configs = set()
    for module_name, module in list(sys.modules.items()):
        if module is None or not module_name.startswith("medlogserver"):
            continue
        module_config = getattr(module, "config", None)
        if isinstance(module_config, Config) and id(module_config) not in patched_configs:
            patched_configs.add(id(module_config))
            monkeypatch.setattr(module_config, "SQL_DATABASE_URL", url)
        if isinstance(getattr(module, "db_engine", None), AsyncEngine):
            monkeypatch.setattr(module, "db_engine", engine)


@contextlib.contextmanager
def _sqlite_database(tmp_path, enforce_foreign_keys: bool) -> Iterator[tuple]:
    db_file = tmp_path / f"isolated_{uuid.uuid4().hex[:8]}.sqlite"
    schema_engine = create_engine(f"sqlite:///{db_file}")
    SQLModel.metadata.create_all(schema_engine)
    schema_engine.dispose()
    url = f"sqlite+aiosqlite:///{db_file}"
    engine = create_async_engine(
        url,
        future=True,
        # every test drives its own asyncio.run(), so pooled connections must not
        # outlive the loop that opened them
        poolclass=NullPool,
    )
    if enforce_foreign_keys:

        @event.listens_for(engine.sync_engine, "connect")
        def _enable_foreign_keys(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    yield url, engine


def _pg_maintenance_engine(session_url: str) -> sa.Engine:
    """Autocommit connection to the `postgres` database of the test container.

    CREATE/DROP DATABASE can not run inside a transaction. Connecting to the
    maintenance database instead of the session database keeps this away from the
    live server's database entirely.
    """
    url = make_url(session_url).set(database="postgres")
    return sa.create_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)


def _drop_pg_database(maintenance: sa.Engine, name: str):
    with maintenance.connect() as conn:
        # PostgreSQL 12 (the test container) has no DROP DATABASE ... WITH (FORCE)
        conn.execute(
            sa.text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :name AND pid <> pg_backend_pid()"
            ),
            {"name": name},
        )
        conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}"'))


@contextlib.contextmanager
def pg_template_database() -> Iterator[str]:
    """A database with the current MedLog schema, used as template for scratch DBs.

    `CREATE DATABASE ... TEMPLATE` copies it in a fraction of the time
    `create_all` needs, which matters with one scratch database per test. The
    session scoped `isolated_pg_template` fixture in conftest.py holds it.
    """
    session_url = os.environ["SQL_DATABASE_URL"]
    maintenance = _pg_maintenance_engine(session_url)
    name = f"{_PG_SCRATCH_DB_PREFIX}template_{uuid.uuid4().hex[:8]}"
    with maintenance.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    try:
        schema_engine = sa.create_engine(
            make_url(session_url).set(database=name), poolclass=NullPool
        )
        try:
            SQLModel.metadata.create_all(schema_engine)
        finally:
            # a template must have no open connections when it is copied
            schema_engine.dispose()
        yield name
    finally:
        _drop_pg_database(maintenance, name)
        maintenance.dispose()


@contextlib.contextmanager
def _postgres_database(template_name: str) -> Iterator[tuple]:
    session_url = os.environ["SQL_DATABASE_URL"]
    maintenance = _pg_maintenance_engine(session_url)
    name = f"{_PG_SCRATCH_DB_PREFIX}{uuid.uuid4().hex}"
    with maintenance.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}" TEMPLATE "{template_name}"'))
    url = make_url(session_url).set(database=name).render_as_string(hide_password=False)
    engine = create_async_engine(url, future=True, poolclass=NullPool)
    try:
        yield url, engine
    finally:
        _drop_pg_database(maintenance, name)
        maintenance.dispose()


@contextlib.contextmanager
def isolated_database(
    kind: IsolatedDbKind, request, tmp_path, monkeypatch
) -> Iterator[IsolatedDb]:
    """An empty MedLog schema of the given kind, wired into the db layer.

    For `postgres` the test is skipped unless the run uses `--db=postgres`, since
    only then is the PostgreSQL test container running.
    """
    if kind == "postgres":
        if request.config.getoption("--db") != "postgres":
            pytest.skip("scratch PostgreSQL database needs --db=postgres")
        template_name = request.getfixturevalue("isolated_pg_template")
        database = _postgres_database(template_name)
    elif kind in ("sqlite_fk_off", "sqlite_fk_on"):
        database = _sqlite_database(tmp_path, enforce_foreign_keys=kind == "sqlite_fk_on")
    else:
        raise ValueError(f"Unknown isolated database kind '{kind}'")

    with database as (url, engine):
        _patch_db_layer(monkeypatch, engine, url)
        try:
            yield IsolatedDb(kind=kind, url=url, engine=engine)
        finally:
            # NullPool keeps nothing open between statements, but a connection
            # still checked out (a failed test) has to go before the DROP DATABASE
            asyncio.run(engine.dispose())


@pytest.fixture(params=ISOLATED_DB_KINDS)
def isolated_db(request, tmp_path, monkeypatch) -> Iterator[IsolatedDb]:
    """An empty MedLog schema per test on SQLite (FK off and on) and PostgreSQL."""
    with isolated_database(request.param, request, tmp_path, monkeypatch) as db:
        yield db
