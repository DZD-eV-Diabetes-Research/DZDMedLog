from typing import Dict, List, Optional
import logging
import os
import yaml
import sys
import asyncio
import json
import argparse
from fastapi import FastAPI
from pathlib import Path
import sys, os
from contextlib import asynccontextmanager
import time
import multiprocessing
# Main can be started with arguments. Lets parse these first.


def build_arg_parser() -> argparse.ArgumentParser:
    arg_parser = argparse.ArgumentParser("DZDMedLog")
    arg_parser.add_argument(
        "--set_version_file",
        help="Set this flag to just write the __version__.py file based on the git version. Only needed for CI/CD pipeline.",
        action="store_true",
    )
    arg_parser.add_argument(
        "--app_version",
        help="Overwrite the automatic version extraction based on the git metadata. Only usable in combination with --set_version_file",
    )
    arg_parser.add_argument(
        "--run_worker_only",
        help="Set this flag to just run the background worker without the unvicorn webserver.",
        action="store_true",
    )
    arg_parser.add_argument(
        "--setup_database_only",
        help="Set this flag to just run the seeding or migration on the database.",
        action="store_true",
    )
    from medlogserver.access.cli import add_access_commands

    # Optional, so that starting without arguments still runs the server.
    add_access_commands(arg_parser.add_subparsers(dest="command"))
    return arg_parser


# Add MedLogServer to global Python modules.
# This way we address medlogserver as a module for imports without installing it first.
# e.g. "from medlogserver import config"
if __name__ == "__main__":
    MODULE_DIR = Path(__file__).parent
    MODULE_PARENT_DIR = MODULE_DIR.parent.absolute()
    sys.path.insert(0, os.path.normpath(MODULE_PARENT_DIR))

    multiprocessing.set_start_method("fork")

# Import and load config
from medlogserver.config import Config

# memory profiling- uncomment for activating
"""
print(
   "WARNING by Tim: Memory Profiler is still enabled. This degrades perfomance drasticly. Please remove for production!!!!"
)
from memory_profiler import profile
@profile
"""


def start():
    from medlogserver.utils import db_url_for_logging, get_version

    print(
        f"Start medlogserver version: {get_version()} under user with id {os.getuid()}"
    )
    from medlogserver.log import (
        get_logger,
        get_loglevel,
        get_uvicorn_loglevel,
        APP_LOGGER_DEFAULT_NAME,
    )
    from medlogserver.run_db_migrations import run_db_migrations

    from medlogserver.startup import prepare_server_start

    import uvicorn
    from uvicorn.config import LOGGING_CONFIG

    from medlogserver.worker.worker import run_background_worker

    config = Config()
    log = get_logger()
    log.info(f"LOG_LEVEL: {config.LOG_LEVEL}")
    log.info(f"UVICORN_LOG_LEVEL: {get_uvicorn_loglevel()}")
    db_url_for_log = db_url_for_logging(config.SQL_DATABASE_URL)
    log.info(f"DATABASE URL: {db_url_for_log or '(could not be parsed, not shown)'}")

    log.info("Parse config for completeness...")
    log.debug(
        f"----CONFIG-----\n\n{yaml.dump(config.dump_for_log(), sort_keys=False, indent=2)}\n\n----CONFIG-END-----"
    )

    log.info("...config ok!")

    if config.CLIENT_URL == config.get_server_url():
        if (
            not Path(config.FRONTEND_FILES_DIR).exists()
            or not Path(config.FRONTEND_FILES_DIR, "index.html").exists()
        ):
            raise ValueError(
                "Can not find frontend files. Maybe you need to build the frontend first. Try to run 'make frontend'"
            )

    run_db_migrations()

    uvicorn_log_config: Dict = LOGGING_CONFIG
    # uvicorn_log_config["disable_existing_loggers"] = False  # ← Add this line
    # uvicorn_log_config["loggers"][APP_LOGGER_DEFAULT_NAME] = {
    #    "handlers": ["default"],
    #    "level": get_loglevel(),
    # }

    from medlogserver.app import fast_api_app_container

    fast_api_app_container.dump_open_api_specification(
        Path(Path(__file__).parent, "../../openapi.json")
    )

    log.info("Start uvicorn server...")
    uvicorn_config = uvicorn.Config(
        app=fast_api_app_container.app,
        host=config.SERVER_LISTENING_HOST,
        port=config.SERVER_LISTENING_PORT,
        log_level=get_uvicorn_loglevel(),
        log_config=uvicorn_log_config,
        lifespan="on",
        # Forwarded headers are handled by ExternalUrlMiddleware instead, so
        # that there is one trusted-proxy list and the behaviour is identical
        # under any ASGI server. Leaving uvicorn's handler on would give a
        # second, differently configured list.
        proxy_headers=False,
    )
    uvicorn_server = uvicorn.Server(config=uvicorn_config)

    if config.DEMO_MODE:
        log.warning(
            f"Hey, we are in demo mode. Login as admin with the following account:"
        )
        log.info(
            f"USERNAME: {config.ADMIN_USER_NAME}\nPASSWORD: {config.ADMIN_USER_PW.get_secret_value()}"
        )

    background_worker: Optional[multiprocessing.Process] = None
    if config.BACKGROUND_WORKER_START_IN_EXTRA_PROCESS:
        # Start the worker before the web server runs: serving blocks until the
        # server shuts down. The fork happens before this process has an event loop
        # or an open database connection, so the worker inherits neither. The
        # migrations have run, and the worker waits on its own for the default jobs
        # that prepare_server_start() creates.
        background_worker = run_background_worker(run_in_extra_process=True)

    async def _run():
        await prepare_server_start()
        await uvicorn_server.serve()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        log.info("KeyboardInterrupt shutdown...")
    finally:
        if background_worker is not None:
            stop_background_worker(background_worker)


def stop_background_worker(
    background_worker: multiprocessing.Process, timeout_sec: float = 3
):
    """Terminate the worker process started with the web server, kill it if needed."""
    from medlogserver.log import get_logger

    log = get_logger()
    if not background_worker.is_alive():
        return
    log.info("Stop background worker process...")
    background_worker.terminate()
    background_worker.join(timeout=timeout_sec)
    if background_worker.is_alive():
        log.info("Kill background worker...")
        background_worker.kill()
        background_worker.join()


def main(argv: Optional[List[str]] = None):
    """Entry point of `python ./main.py` and of the `medlogserver` console script."""
    arguments = build_arg_parser().parse_args(argv)

    if arguments.command == "access":
        from medlogserver.access.cli import run_access_command

        sys.exit(run_access_command(arguments))
    if arguments.set_version_file:
        print("Write `__version__.py` file...")
        from medlogserver.utils import write_version_file

        app_version_overwrite = None
        if arguments.app_version:
            app_version_overwrite = arguments.app_version
        version_file = write_version_file(version=app_version_overwrite)
        version = version_file.read_text()
        print(f"Wrote '{version}' into '{version_file.absolute()}'")
        exit()
    if arguments.setup_database_only:
        print("Intitialise or migrate database only...")
        from medlogserver.run_db_migrations import run_db_migrations

        run_db_migrations()
        exit()
    if arguments.run_worker_only:
        print("Run only background server.")
        from medlogserver.worker.worker import run_background_worker

        run_background_worker(run_in_extra_process=False)
    else:
        start()


if __name__ == "__main__":
    main()
