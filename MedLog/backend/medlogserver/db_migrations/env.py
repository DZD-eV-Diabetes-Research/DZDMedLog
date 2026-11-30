import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context


# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config


##TIM: Load DB url and metadata from medlog config
import sys
import os
from pathlib import Path

MODULE_DIR = Path(__file__).parent.parent
MODULE_PARENT_DIR = MODULE_DIR.parent.absolute()
sys.path.insert(0, os.path.normpath(MODULE_PARENT_DIR))
from medlogserver.config import Config as MedLogServerConfig

# The migrations only need the database URL. Placeholders for the required
# settings that have nothing to do with it let the alembic CLI run without a
# full configuration. They are passed to this one config object only and never
# written to os.environ: the server runs the migrations in its own process, and
# every config object created afterwards must still see the configured values.
medlogserver_config = MedLogServerConfig(
    SERVER_SESSION_SECRET="PLACEHOLDER_with_64_chars08weozhfkjdshm,ujkghizutg7izulkjfjdet7g",
    ADMIN_USER_PW="PLACEHOLDER",
)


from sqlmodel import SQLModel
from medlogserver.model.__tables__ import all_tables
from medlogserver.utils import db_url_for_logging


# Never print the password of the database URL into the server log.
_db_url_for_log = db_url_for_logging(medlogserver_config.SQL_DATABASE_URL)
if _db_url_for_log is not None:
    print(f"RUN MIGRATIONS ON DB: {_db_url_for_log}")
else:
    print("RUN MIGRATIONS ON DB (the database URL could not be parsed, not shown)")
# The alembic config interpolates "%" (ConfigParser). A percent-encoded password
# (the way to put "@", ":" or "/" into it) must reach the engine unchanged, and
# must not end up in an interpolation error message.
config.set_main_option(
    "sqlalchemy.url", str(medlogserver_config.SQL_DATABASE_URL).replace("%", "%%")
)
target_metadata = SQLModel.metadata
##/Tim

# Interpret the config file for Python logging.
# This line sets up loggers basically.
# if config.config_file_name is not None:
#    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
# target_metadata = None

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
