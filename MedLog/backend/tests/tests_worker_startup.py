"""The web server starts the background worker in its default mode (issue #411).

`main.start()` used to run the web server first and reach the worker start only
after the server had stopped, so with the default
BACKGROUND_WORKER_START_IN_EXTRA_PROCESS=true no worker ever ran: no drug import,
no automatic update and no recovery of an interrupted import.

These tests run `start()` with the migrations, `prepare_server_start()`, the uvicorn
server and the worker process replaced by recorders, and check the order: migrations,
worker start, `prepare_server_start()`, serving, and the worker stopped after the server
has stopped.
No server, worker or database is started.
"""

from typing import List

import pytest
import uvicorn

from medlogserver import main as main_module
from medlogserver.app import fast_api_app_container
import medlogserver.startup as startup_module
import medlogserver.run_db_migrations as migrations_module
import medlogserver.worker.worker as worker_module


class _FakeWorkerProcess:
    def __init__(self, events: List[str]):
        self.events = events
        self.alive = True

    def is_alive(self) -> bool:
        return self.alive

    def terminate(self):
        self.events.append("worker terminated")
        self.alive = False

    def join(self, timeout=None):
        pass

    def kill(self):
        self.events.append("worker killed")
        self.alive = False


@pytest.fixture
def start_recorder(monkeypatch):
    """Replace everything `start()` starts and record the calls in order."""
    events: List[str] = []
    state = {"serve_error": None}

    def fake_migrations():
        events.append("migrations")

    async def fake_prepare_server_start():
        events.append("prepare_server_start")

    def fake_run_background_worker(run_in_extra_process: bool = True, event_loop=None):
        events.append(f"worker started (extra process: {run_in_extra_process})")
        return _FakeWorkerProcess(events)

    async def fake_serve(self, sockets=None):
        events.append("serve")
        if state["serve_error"] is not None:
            raise state["serve_error"]

    monkeypatch.setattr(migrations_module, "run_db_migrations", fake_migrations)
    monkeypatch.setattr(
        startup_module, "prepare_server_start", fake_prepare_server_start
    )
    monkeypatch.setattr(worker_module, "run_background_worker", fake_run_background_worker)
    monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
    # start() writes the OpenAPI file of the repository, a test must not.
    monkeypatch.setattr(
        fast_api_app_container, "dump_open_api_specification", lambda path: None
    )
    # The frontend files of a checkout may not be built.
    monkeypatch.setenv("CLIENT_URL", "http://client.example.invalid")
    monkeypatch.setenv("DEMO_MODE", "false")
    return events, state


def test_default_mode_starts_the_worker_before_the_server_serves(
    start_recorder, monkeypatch
):
    events, _ = start_recorder
    monkeypatch.setenv("BACKGROUND_WORKER_START_IN_EXTRA_PROCESS", "true")

    main_module.start()

    assert events == [
        "migrations",
        "worker started (extra process: True)",
        "prepare_server_start",
        "serve",
        "worker terminated",
    ]


def test_no_worker_when_the_worker_runs_in_its_own_container(
    start_recorder, monkeypatch
):
    events, _ = start_recorder
    monkeypatch.setenv("BACKGROUND_WORKER_START_IN_EXTRA_PROCESS", "false")

    main_module.start()

    assert events == ["migrations", "prepare_server_start", "serve"]


def test_worker_is_stopped_when_the_server_fails(start_recorder, monkeypatch):
    events, state = start_recorder
    monkeypatch.setenv("BACKGROUND_WORKER_START_IN_EXTRA_PROCESS", "true")
    state["serve_error"] = RuntimeError("port in use")

    with pytest.raises(RuntimeError, match="port in use"):
        main_module.start()

    assert events[-2:] == ["serve", "worker terminated"]
