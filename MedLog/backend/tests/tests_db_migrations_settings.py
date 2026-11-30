"""Running the database migrations must not change the settings of the process.

The server runs the alembic migrations in its own process before it builds the
web app. Every Config object created after that must still see the values the
operator configured, not values the migration environment needed for itself.
In-process style: no live server involved, the migrations run against a
temporary SQLite database.
"""

import json
import os

import pytest

from medlogserver.config import Config
from medlogserver.run_db_migrations import run_db_migrations

REAL_SESSION_SECRET = "configured_session_secret_" + "x" * 64
REAL_ADMIN_PW = "configured-admin-password"


def _config_without_dotenv() -> Config:
    # A local .env file (e.g. a developer's medlogserver/.env) takes precedence over
    # secret files and must not decide what these tests see.
    return Config(_env_file=None)


@pytest.fixture
def migration_db(tmp_path, monkeypatch):
    db_file = tmp_path / "migrations.sqlite"
    monkeypatch.setenv("SQL_DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    return db_file


def test_migrations_keep_configured_settings(migration_db, monkeypatch):
    monkeypatch.setenv("SERVER_SESSION_SECRET", REAL_SESSION_SECRET)
    monkeypatch.setenv("ADMIN_USER_PW", REAL_ADMIN_PW)

    run_db_migrations()

    assert migration_db.exists()
    assert os.environ["SERVER_SESSION_SECRET"] == REAL_SESSION_SECRET
    assert os.environ["ADMIN_USER_PW"] == REAL_ADMIN_PW
    config = _config_without_dotenv()
    assert config.SERVER_SESSION_SECRET.get_secret_value() == REAL_SESSION_SECRET
    assert config.ADMIN_USER_PW.get_secret_value() == REAL_ADMIN_PW


def test_migrations_keep_settings_from_secret_files(
    migration_db, tmp_path, monkeypatch
):
    # Environment variables take precedence over secret files (e.g. Docker
    # secrets), so the migrations must not leave any value in the environment.
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "SERVER_SESSION_SECRET").write_text(REAL_SESSION_SECRET + "\n")
    (secrets_dir / "ADMIN_USER_PW").write_text(REAL_ADMIN_PW + "\n")
    monkeypatch.setenv("MEDLOG_SECRETS_DIR", str(secrets_dir))
    monkeypatch.delenv("SERVER_SESSION_SECRET", raising=False)
    monkeypatch.delenv("ADMIN_USER_PW", raising=False)

    run_db_migrations()

    assert "SERVER_SESSION_SECRET" not in os.environ
    assert "ADMIN_USER_PW" not in os.environ
    config = _config_without_dotenv()
    assert config.SERVER_SESSION_SECRET.get_secret_value() == REAL_SESSION_SECRET
    assert config.ADMIN_USER_PW.get_secret_value() == REAL_ADMIN_PW


#####
# The database password stays out of the log
#####

DB_PASSWORD = "Sup3rS3cret-db-pw"


@pytest.mark.parametrize(
    "url, expected",
    [
        (
            f"postgresql+psycopg://medlog:{DB_PASSWORD}@db.example:5432/medlog",
            "postgresql+psycopg://medlog:***@db.example:5432/medlog",
        ),
        (
            f"postgresql+psycopg://medlog@db.example/medlog?sslmode=require&password={DB_PASSWORD}",
            "postgresql+psycopg://medlog@db.example/medlog?password=%2A%2A%2A&sslmode=require",
        ),
        (
            "postgresql+psycopg://medlog@db.example/medlog",
            "postgresql+psycopg://medlog@db.example/medlog",
        ),
        (
            "sqlite+aiosqlite:////opt/medlog/medlog.sqlite",
            "sqlite+aiosqlite:////opt/medlog/medlog.sqlite",
        ),
        ("sqlite+aiosqlite:///:memory:", "sqlite+aiosqlite:///:memory:"),
        # libpq's passphrase of an encrypted client key
        (
            f"postgresql+psycopg://medlog@db.example/medlog?sslmode=verify-full&sslpassword={DB_PASSWORD}",
            "postgresql+psycopg://medlog@db.example/medlog?sslmode=verify-full&sslpassword=%2A%2A%2A",
        ),
        # a percent-encoded "@" in the password
        (
            "postgresql+psycopg://medlog:Sup3r%40S3cret@db.example/medlog",
            "postgresql+psycopg://medlog:***@db.example/medlog",
        ),
        # an unencoded "@" in the password: the parser would put "ss" into the host
        ("postgresql+asyncpg://medlog:p@ss@db:5432/medlog", None),
        (f"postgresql+asyncpg://medlog:{DB_PASSWORD}@x@db:5432/medlog", None),
        (f"no url at all {DB_PASSWORD}", None),
        ("", None),
    ],
)
def test_db_url_for_logging_masks_the_password(url, expected):
    from medlogserver.utils import db_url_for_logging

    assert db_url_for_logging(url) == expected


@pytest.mark.parametrize(
    "password, password_in_url",
    [
        (DB_PASSWORD, DB_PASSWORD),
        # percent-encoded, the alembic config must not choke on the "%"
        ("Sup3r@S3cret", "Sup3r%40S3cret"),
    ],
)
def test_migrations_do_not_print_the_database_password(
    monkeypatch, capsys, caplog, password, password_in_url
):
    # Nothing listens on port 1, the migrations fail right after printing the URL.
    monkeypatch.setenv(
        "SQL_DATABASE_URL",
        f"postgresql+psycopg://medlog:{password_in_url}@127.0.0.1:1/medlog",
    )

    with pytest.raises(Exception) as error:
        run_db_migrations()

    captured = capsys.readouterr()
    output = captured.out + captured.err + caplog.text
    assert "RUN MIGRATIONS ON DB: postgresql+psycopg://medlog:***@127.0.0.1:1/medlog" in output
    for secret in (password, password_in_url):
        assert secret not in output
        assert secret not in str(error.value)
    # the migrations got to the connection, the URL reached the engine
    assert "interpolation" not in str(error.value)
    # the list of all metadata tables is no longer printed
    assert "SQLModel.metadata.tables" not in output


def test_migrations_print_no_url_that_can_not_be_parsed(monkeypatch, capsys):
    monkeypatch.setenv("SQL_DATABASE_URL", f"not-a-database-url-{DB_PASSWORD}")

    with pytest.raises(Exception):
        run_db_migrations()

    captured = capsys.readouterr()
    assert "RUN MIGRATIONS ON DB" in captured.out
    assert DB_PASSWORD not in captured.out + captured.err


def test_migrations_keep_a_percent_sign_in_the_database_url(tmp_path, monkeypatch):
    """The alembic config interpolates "%", the URL must reach the engine as it is."""
    db_file = tmp_path / "100% medlog" / "migrations.sqlite"
    db_file.parent.mkdir()
    monkeypatch.setenv("SQL_DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")

    run_db_migrations()

    assert db_file.exists()


def test_config_dump_for_the_log_holds_no_secrets(monkeypatch):
    storage_secret = "oidc-token-storage-secret-for-the-dump-test"
    monkeypatch.setenv(
        "SQL_DATABASE_URL", f"postgresql+psycopg://medlog:{DB_PASSWORD}@db.example/medlog"
    )
    monkeypatch.setenv("AUTH_OIDC_TOKEN_STORAGE_SECRET", storage_secret)
    monkeypatch.setenv("SERVER_SESSION_SECRET", REAL_SESSION_SECRET)
    monkeypatch.setenv("ADMIN_USER_PW", REAL_ADMIN_PW)

    dump = _config_without_dotenv().dump_for_log()

    dumped = json.dumps(dump)
    for secret in (DB_PASSWORD, storage_secret, REAL_SESSION_SECRET, REAL_ADMIN_PW):
        assert secret not in dumped
    assert dump["SQL_DATABASE_URL"] == "postgresql+psycopg://medlog:***@db.example/medlog"
    assert dump["AUTH_OIDC_TOKEN_STORAGE_SECRET"] == "**********"
