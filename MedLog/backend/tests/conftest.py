import os
import sys
import json
import time
import threading
import subprocess
import logging
import tempfile
from pathlib import Path
from typing import Dict, Optional

import pytest

logger = logging.getLogger("conftest")

# Add backend/ to sys.path so medlogserver is importable during collection
TESTS_DIR = Path(__file__).parent
BACKEND_DIR = TESTS_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

# Resolve git root so server subprocesses run from there — setuptools_scm's
# get_version() uses CWD as root, so it needs to be the repo root to find .git.
def _find_git_root() -> Path:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(BACKEND_DIR),
            stderr=subprocess.DEVNULL,
        )
        return Path(out.decode().strip())
    except (subprocess.CalledProcessError, FileNotFoundError):
        return BACKEND_DIR

GIT_ROOT = _find_git_root()

from statics import (
    DB_PATH,
    DOT_ENV_FILE_PATH,
    ADMIN_USER_EMAIL,
    ADMIN_USER_PW,
    ADMIN_USER_NAME,
    DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB,
    SYSTEM_ANNOUNCEMENTS,
    EVENT_TYPES,
    OIDC_TEST_PROVIDER_DISPLAY_NAME,
    OIDC_TEST_PROVIDER_SLUG,
    OIDC_TEST_STUDY_NAME,
    OIDC_TEST_KEYED_STUDY_KEY,
    OIDC_TEST_EXPORTER_GROUP,
    OIDC_TEST_ALL_STUDIES_GROUP,
    OIDC_TEST_ROLE_GROUP,
    OIDC_TEST_INTERVIEWER_GROUP,
    OIDC_TEST_STUDY_ADMIN_GROUP,
    OIDC_TEST_NONEXISTENT_STUDY_NAME,
)


def set_config_for_test_env():
    os.environ["MEDLOG_DOT_ENV_FILE"] = DOT_ENV_FILE_PATH
    sql_database_url = os.getenv("SQL_DATABASE_URL")
    os.environ["SQL_DATABASE_URL"] = (
        sql_database_url
        if sql_database_url is not None
        else f"sqlite+aiosqlite:///{DB_PATH}"
    )
    os.environ["ADMIN_USER_NAME"] = ADMIN_USER_NAME
    os.environ["ADMIN_USER_PW"] = ADMIN_USER_PW
    os.environ["ADMIN_USER_EMAIL"] = ADMIN_USER_EMAIL
    os.environ["SERVER_SESSION_SECRET"] = (
        "asdöghjsekrhsergl669823jsakdgl!32kgsadefghs5gakljghlkej5h30985zu0awgh0j34g093a4jgh09ajg09j340tgjhj45po"
    )
    # The test server speaks plain http on this port. This is now load-bearing:
    # post-login redirects are absolute URLs built from CLIENT_URL.
    os.environ["CLIENT_URL"] = "http://localhost:8888"
    os.environ["BRANDING_SUPPORT_EMAIL_ADDRESS"] = "mytest@test.de"
    os.environ["DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB"] = str(
        DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB
    )
    os.environ["SYSTEM_ANNOUNCEMENTS"] = json.dumps(SYSTEM_ANNOUNCEMENTS)
    # Events without an `event_type_mode` behave as before, so this does not change the
    # other tests. The "switched off" behaviour is covered in-process in tests_event_type.py.
    os.environ["EVENT_TYPES"] = json.dumps(EVENT_TYPES)
    # Off by default. The live suite needs it on, the "switched off" behaviour is
    # covered in-process in tests_api_token_management.py.
    os.environ["API_TOKEN_MANAGEMENT_ENABLED"] = "true"
    # MedLog deletes old drug data downloads in this directory. Keep the tests away
    # from the default one, which a local dev server may use.
    os.environ.setdefault(
        "DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR",
        str(Path(tempfile.gettempdir(), f"medlog_tests_drugdata_{os.getpid()}")),
    )


# Set env vars at module level so they're in place before any test module is
# imported during pytest's collection phase.
set_config_for_test_env()

# ── Postgres docker constants ─────────────────────────────────────────────────
_PG_CONTAINER = "medlog-testing-postgres"
_PG_USER = "medlog"
_PG_PW = "123456"
_PG_PORT = 5432
_PG_DB = "medlog"
_PG_URL = f"postgresql+psycopg://{_PG_USER}:{_PG_PW}@localhost:{_PG_PORT}/{_PG_DB}"
# ─────────────────────────────────────────────────────────────────────────────


def pytest_addoption(parser):
    parser.addoption(
        "--db",
        default="postgres",
        choices=["postgres", "sqlite"],
        help="Database backend: 'postgres' (default, Docker) or 'sqlite'",
    )


def _database_url_for(db: str) -> str:
    return _PG_URL if db == "postgres" else f"sqlite+aiosqlite:///{DB_PATH}"


def pytest_configure(config):
    """Pin SQL_DATABASE_URL before any test module gets imported.

    medlogserver.db._session binds `config = Config()` at import time, so the
    URL that is in os.environ during collection is the one the test process
    itself talks to for the whole run. Setting it only in the `database`
    fixture is too late: test modules that import medlogserver models during
    collection pin the SQLite fallback from set_config_for_test_env(), while
    the server subprocess runs against Postgres, and direct DB assertions in
    tests then query an empty SQLite file.
    """
    os.environ["SQL_DATABASE_URL"] = _database_url_for(config.getoption("--db"))


def _resync_db_engine():
    """Drop the cached engine so it is rebuilt from the current env.

    Safety net for the case that something imported medlogserver.db._session
    before pytest_configure() ran.
    """
    from medlogserver.config import Config
    from medlogserver.db import _session

    _session.config = Config()
    _session._db_engine = None
    _session._async_session_factory = None

_OIDC_TEST_USERS = [
    {
        "sub": "oidc-role-test-user",
        "userinfo": {
            "name": "oidc-role-test-user",
            "email": "oidc-role-test@test.com",
            "given_name": "OIDC Role Test",
            "groups": [OIDC_TEST_ROLE_GROUP],
        },
    },
    {
        "sub": "oidc-relogin-test-user",
        "userinfo": {
            "name": "oidc-relogin-test-user",
            "email": "oidc-relogin-test@test.com",
            "given_name": "OIDC Relogin Test",
            "groups": [OIDC_TEST_ROLE_GROUP],
        },
    },
    {
        "sub": "oidc-study-perm-test-user",
        "userinfo": {
            "name": "oidc-study-perm-test-user",
            "email": "oidc-study-perm-test@test.com",
            "given_name": "OIDC Study Perm Test",
            "groups": [OIDC_TEST_INTERVIEWER_GROUP],
        },
    },
    {
        # Dedicated account for the "a deactivated user can not log in via OIDC" test.
        # It gets its own sub and no groups so that deactivating it can never leak into
        # another test that shares the account.
        "sub": "oidc-deactivated-test-user",
        "userinfo": {
            "name": "oidc-deactivated-test-user",
            "email": "oidc-deactivated-test@test.com",
            "given_name": "OIDC Deactivated Test",
            "groups": [],
        },
    },
    {
        # Dedicated account for the api token management tests (issue #198).
        "sub": "oidc-api-token-test-user",
        "userinfo": {
            "name": "oidc-api-token-test-user",
            "email": "oidc-api-token-test@test.com",
            "given_name": "OIDC Api Token Test",
            "groups": [],
        },
    },
]

_oidc_mock_ctx = None


def _start_oidc_mock():
    global _oidc_mock_ctx
    try:
        import oidc_provider_mock
        import requests as _requests
    except ImportError:
        logger.warning("oidc_provider_mock not installed — skipping OIDC test setup")
        return

    ctx = oidc_provider_mock.run_server_in_thread(port=0)
    server = ctx.__enter__()
    _oidc_mock_ctx = ctx

    mock_url = f"http://localhost:{server.server_port}"
    os.environ["OIDC_MOCK_SERVER_URL"] = mock_url
    logger.info("OIDC mock server started at %s", mock_url)

    for user in _OIDC_TEST_USERS:
        res = _requests.put(f"{mock_url}/users/{user['sub']}", json=user)
        res.raise_for_status()

    provider_config = {
        "PROVIDER_DISPLAY_NAME": OIDC_TEST_PROVIDER_DISPLAY_NAME,
        "CONFIGURATION_ENDPOINT": f"{mock_url}/.well-known/openid-configuration",
        "CLIENT_ID": "test-client-id",
        "CLIENT_SECRET": "test-client-secret",
        # Old setting names on purpose: the live suite also proves they are still read.
        "USER_NAME_ATTRIBUTE": "name",
        "USER_DISPLAY_NAME_ATTRIBUTE": "given_name",
        "USER_MAIL_ATTRIBUTE": "email",
        "USER_GROUPS_ATTRIBUTE": "groups",
        "ROLE_MAPPING": {
            OIDC_TEST_ROLE_GROUP: ["medlog-admin"],
            OIDC_TEST_ALL_STUDIES_GROUP: ["viewer"],
        },
        "AUTO_CREATE_STUDY_FROM_MAPPING": True,
        "STUDY_PERMISSION_MAPPING": {
            OIDC_TEST_STUDY_NAME: {
                OIDC_TEST_INTERVIEWER_GROUP: ["is_study_interviewer"],
                OIDC_TEST_STUDY_ADMIN_GROUP: ["is_study_admin"],
            },
            OIDC_TEST_NONEXISTENT_STUDY_NAME: {
                OIDC_TEST_INTERVIEWER_GROUP: ["is_study_interviewer"],
            },
            OIDC_TEST_KEYED_STUDY_KEY: {OIDC_TEST_EXPORTER_GROUP: ["exporter"]},
        },
    }
    os.environ["AUTH_OIDC_TOKEN_STORAGE_SECRET"] = "oidc-test-storage-secret-42"
    os.environ["AUTH_OIDC_PROVIDERS"] = json.dumps([provider_config])
    logger.info("OIDC provider configured with slug '%s'", OIDC_TEST_PROVIDER_SLUG)


def _stop_oidc_mock():
    global _oidc_mock_ctx
    if _oidc_mock_ctx is not None:
        _oidc_mock_ctx.__exit__(None, None, None)
        _oidc_mock_ctx = None


MEDLOG_MAIN = BACKEND_DIR / "medlogserver" / "main.py"


# ── Database lifecycle helpers ────────────────────────────────────────────────

def _docker(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True)


def _setup_postgres() -> str:
    if _docker("info").returncode != 0:
        pytest.exit(
            "--db=postgres requires Docker. Use --db=sqlite if Docker is unavailable.",
            returncode=3,
        )
    logger.info("Stopping any leftover postgres container...")
    _docker("stop", _PG_CONTAINER)
    _docker("rm", _PG_CONTAINER)

    logger.info("Starting postgres container '%s'...", _PG_CONTAINER)
    result = _docker(
        "run", "-d",
        "--name", _PG_CONTAINER,
        "-e", f"POSTGRES_PASSWORD={_PG_PW}",
        "-e", f"POSTGRES_USER={_PG_USER}",
        "-e", f"POSTGRES_DB={_PG_DB}",
        "-p", f"{_PG_PORT}:5432",
        "docker.io/library/postgres:12-alpine",
    )
    if result.returncode != 0:
        pytest.exit(
            f"docker run failed: {result.stderr.decode().strip()}", returncode=3
        )

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if _docker("exec", _PG_CONTAINER, "pg_isready", "-U", "postgres").returncode == 0:
            logger.info("Postgres is ready.")
            return _PG_URL
        time.sleep(1)

    pytest.exit("Postgres container did not become ready within 30s.", returncode=3)


def _teardown_postgres():
    logger.info("Stopping postgres container (keeping it for inspection)...")
    _docker("stop", _PG_CONTAINER)
    logger.info(
        "To inspect the DB:\n"
        "  docker start %s\n"
        "  Connection string: %s",
        _PG_CONTAINER,
        _PG_URL,
    )


# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def database(request):
    db = request.config.getoption("--db")

    if db == "postgres":
        url = _setup_postgres()
    else:
        from utils import get_dot_env_file_variable
        reset = os.getenv(
            "MEDLOG_TESTS_RESET_DB",
            get_dot_env_file_variable(DOT_ENV_FILE_PATH, "MEDLOG_TESTS_RESET_DB", default="True"),
        ).lower() in ("true", "1", "t", "y", "yes")
        if reset:
            Path(DB_PATH).unlink(missing_ok=True)
            logger.info("Deleted SQLite DB at %s", DB_PATH)
        url = _database_url_for("sqlite")
        logger.info("SQLite DB will persist at %s after the run.", DB_PATH)

    os.environ["SQL_DATABASE_URL"] = url
    _resync_db_engine()
    logger.info("Database URL: %s", url.replace(_PG_PW, "***"))

    yield

    if db == "postgres":
        _teardown_postgres()


@pytest.fixture(scope="session")
def isolated_pg_template(database):
    """Schema template for the scratch PostgreSQL databases of `isolated_db`.

    Lives here so every test module that imports the `isolated_db` fixture sees
    it. The import is deferred because isolated_db.py imports medlogserver, which
    must not happen before pytest_configure() pinned the database URL.
    """
    from isolated_db import pg_template_database

    with pg_template_database() as name:
        yield name


def _start_subprocess(
    label: str, cmd: list, extra_env: Optional[Dict[str, str]] = None
) -> subprocess.Popen:
    """Start a subprocess and stream its combined stdout+stderr through the logger."""
    proc = subprocess.Popen(
        cmd,
        env={**os.environ, **(extra_env or {})},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=str(GIT_ROOT),
    )

    def _stream():
        for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            if line:
                logger.debug("[%s] %s", label, line)

    threading.Thread(target=_stream, daemon=True, name=f"{label}-logger").start()
    return proc


def _only_in_process_tests(session) -> bool:
    """True if every selected test is marked `no_live_server`.

    Iterating on in-process tests (resolver, migrations, config) then takes seconds instead of
    waiting for the server start and the initial drug import.
    """
    items = getattr(session, "items", None) or []
    return bool(items) and all(
        item.get_closest_marker("no_live_server") is not None for item in items
    )


@pytest.fixture(scope="session", autouse=True)
def live_server(request):
    if _only_in_process_tests(request.session):
        logger.info("Only in-process tests selected, the live server is not started.")
        yield
        return
    request.getfixturevalue("database")
    import requests
    import urllib3
    from utils import (
        get_medlogserver_base_url,
        authorize_for_access_token,
        req,
    )

    # Start OIDC mock before server processes so OIDC env vars are in os.environ
    _start_oidc_mock()

    # Run main.py as a real script (not -c) so __main__.__file__ is set correctly.
    # This mirrors exactly how run_dev_backend_server_with_oidc.sh starts the server.
    logger.info("Starting MedLog server subprocess...")
    # The server runs with LOG_LEVEL=DEBUG because some tests use endpoints that are only
    # enabled in DEBUG mode (e.g. `api/debug/worker/job`). Its output only ends up in this
    # logger at debug level, so it is not noisy. Only set for the server subprocess: the
    # in-process medlogserver loggers write to stdout and would flood `-s` runs.
    server_proc = _start_subprocess(
        "server",
        [sys.executable, str(MEDLOG_MAIN)],
        extra_env={
            "LOG_LEVEL": os.environ.get("LOG_LEVEL", "DEBUG"),
            # The worker runs in its own subprocess below. MedLog supports exactly
            # one background worker, so the web server must not start a second one.
            "BACKGROUND_WORKER_START_IN_EXTRA_PROCESS": "false",
        },
    )
    logger.info("Starting background worker subprocess...")
    worker_proc = _start_subprocess("worker", [sys.executable, str(MEDLOG_MAIN), "--run_worker_only"])

    base_url = get_medlogserver_base_url()
    timeout_sec = 60
    deadline = time.monotonic() + timeout_sec
    last_log = time.monotonic()

    logger.info("Waiting for server at %s ...", base_url)
    while True:
        now = time.monotonic()

        # Detect early crash — show exit code immediately instead of timing out
        if server_proc.poll() is not None:
            worker_proc.terminate()
            _stop_oidc_mock()
            pytest.exit(
                f"Server process exited unexpectedly with code {server_proc.returncode} "
                f"(see [server] log lines above for the traceback).",
                returncode=3,
            )

        if now > deadline:
            server_proc.terminate()
            worker_proc.terminate()
            _stop_oidc_mock()
            pytest.exit(
                f"Server did not respond within {timeout_sec}s — aborting. "
                f"Check [server] log lines above for startup errors.",
                returncode=3,
            )

        if now - last_log >= 10:
            elapsed = int(now - (deadline - timeout_sec))
            logger.info("  still waiting for HTTP... (%ds elapsed)", elapsed)
            last_log = now

        try:
            r = requests.get(f"{base_url}/health")
            r.raise_for_status()
            break
        except (
            requests.HTTPError,
            requests.ConnectionError,
            urllib3.exceptions.MaxRetryError,
        ):
            time.sleep(1)

    logger.info("Server is up — waiting for initialization (drug import, search index)...")

    access_token = authorize_for_access_token(
        username=ADMIN_USER_NAME,
        pw=ADMIN_USER_PW,
        set_as_global_default_login=False,
    )

    last_log = time.monotonic()
    while True:
        now = time.monotonic()
        if now > deadline:
            server_proc.terminate()
            worker_proc.terminate()
            _stop_oidc_mock()
            pytest.exit(
                f"Server did not finish initializing within {timeout_sec}s — aborting.",
                returncode=3,
            )
        if now - last_log >= 10:
            elapsed = int(now - (deadline - timeout_sec))
            logger.info("  still initializing... (%ds elapsed)", elapsed)
            last_log = now
        r = req("api/health/report", access_token=access_token)
        if r["db_working"] and r["drugs_imported"] and r["drug_search_index_working"]:
            break
        time.sleep(2)

    logger.info("Server ready — starting test run.")

    authorize_for_access_token(
        username=ADMIN_USER_NAME,
        pw=ADMIN_USER_PW,
        set_as_global_default_login=True,
    )

    stop_event = threading.Event()

    def _monitor():
        while not stop_event.is_set():
            if server_proc.poll() is not None:
                logger.error("Server process died unexpectedly (exit code %s)", server_proc.returncode)
                os._exit(1)
            if worker_proc.poll() is not None:
                logger.error("Worker process died unexpectedly (exit code %s)", worker_proc.returncode)
                os._exit(1)
            time.sleep(1)

    monitor_thread = threading.Thread(target=_monitor, daemon=True)
    monitor_thread.start()

    yield

    stop_event.set()
    monitor_thread.join()
    server_proc.terminate()
    worker_proc.terminate()
    server_proc.wait(timeout=5)
    worker_proc.wait(timeout=5)
    _stop_oidc_mock()
    logger.info("Test session complete — server shut down.")


@pytest.fixture
def close_opened_studies_afterwards():
    """Collects ids of studies a test opens (`no_permissions`) and closes them again, also
    when the test fails: an open study gives every user data rights in all later tests."""
    from utils import req

    study_ids = []
    yield study_ids
    for study_id in study_ids:
        req(f"api/study/{study_id}", method="patch", b={"no_permissions": False})
