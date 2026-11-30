# self-note to tim: `alembic stamp head` to baptise "existing-before-alembic-introduction"-databases
import os

from pathlib import Path
from typing import Set
import sqlite3
import sys
from urllib.parse import urlparse
from medlogserver.log import get_logger
import alembic.config
from alembic.script import ScriptDirectory

ALEMBIC_INI_PATH = Path(__file__).parent / "alembic.ini"


def _migration_script_directory() -> ScriptDirectory:
    # ScriptDirectory applies the ini's `prepend_sys_path` to sys.path. Keep that
    # from leaking into the calling process, the revision files are loaded by path.
    saved_sys_path = list(sys.path)
    try:
        return ScriptDirectory.from_config(alembic.config.Config(str(ALEMBIC_INI_PATH)))
    finally:
        sys.path[:] = saved_sys_path


def get_db_migration_heads() -> Set[str]:
    """The revision(s) `run_db_migrations()` upgrades the database to."""
    return set(_migration_script_directory().get_heads())


def get_known_db_migration_revisions() -> Set[str]:
    """Every revision this MedLog version ships."""
    return {
        script.revision for script in _migration_script_directory().walk_revisions()
    }


def run_db_migrations():
    """Temporarily change directory, then restore the original."""

    log = get_logger(modulename="DB MIGRATOR")
    log.info("Start DB Migrations")
    original_dir = os.getcwd()
    try:
        alembic_dir = Path(__file__).parent
        os.chdir(alembic_dir)
        alembicArgs = [
            "upgrade",
            "head",
        ]
        log.debug(f"Call alembic (from dir: '{alembic_dir}') with args: {alembicArgs}")
        alembic.config.main(argv=alembicArgs)

    finally:
        log.info("DB Migrations Completed!")
        os.chdir(original_dir)
