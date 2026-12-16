"""Rules of real routes that a live test can not check safely or at all.

The real routers run in a small in-process app. The access context and the CRUDs are replaced
by fakes, so no database and no server are needed, and a refused request provably never
reaches the handler (a broken guard can not start a real drug update).
"""

import asyncio
import datetime
import logging
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from medlogserver.access.capabilities import Capability
from medlogserver.access.context import AccessContext, get_access_context
from medlogserver.access.errors import AccessDenied, access_denied_handler, role_labels_providing
from medlogserver.access.resolver import GrantInput, StudyState, resolve
from medlogserver.access.roles import GrantScope, GrantSource
from medlogserver.api.auth import security
from medlogserver.access.loaders import get_study_of_path
from medlogserver.api.routes import (
    routes_access,
    routes_auth,
    routes_drug,
    routes_drug_db_updater,
    routes_export,
    routes_user_management,
)
from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
from medlogserver.db.drug_data.drug_search.search_interface import (
    SearchEngineNotConfiguredException,
)
from medlogserver.db.user import UserCRUD
from medlogserver.db.user_auth import UserAuthCRUD
from medlogserver.db.user_session import UserSessionCRUD
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.model.study import Study
from medlogserver.model.user import User
from medlogserver.model.worker_job import WorkerJobState

pytestmark = pytest.mark.no_live_server

NOW = datetime.datetime(2026, 12, 14, 12, 0, 0)
ACTIVE_STUDY = uuid.uuid4()
DEACTIVATED_STUDY = uuid.uuid4()
OPEN_STUDY = uuid.uuid4()
STUDIES = [StudyState(ACTIVE_STUDY), StudyState(DEACTIVATED_STUDY, deactivated=True)]


def _context(*grants, studies=STUDIES) -> AccessContext:
    access = resolve(
        user_active=True,
        grants=[
            GrantInput(role=role, scope=scope, source=GrantSource.MANUAL, study_id=study_id)
            for role, scope, study_id in grants
        ],
        studies=studies,
        now=NOW,
    )
    return AccessContext(user_id=uuid.uuid4(), user=None, access=access)


CONTEXTS = {
    "nobody": lambda: _context(),
    "user_manager": lambda: _context(("user_manager", GrantScope.INSTANCE, None)),
    "coordinator": lambda: _context(("study_coordinator", GrantScope.INSTANCE, None)),
    "exporter": lambda: _context(("exporter", GrantScope.STUDY, ACTIVE_STUDY)),
    "exporter_all": lambda: _context(("exporter", GrantScope.ALL_STUDIES, None)),
    "viewer": lambda: _context(("viewer", GrantScope.STUDY, ACTIVE_STUDY)),
    "study_admin": lambda: _context(("study_admin", GrantScope.STUDY, ACTIVE_STUDY)),
    "interviewer_of_deactivated_study": lambda: _context(
        ("interviewer", GrantScope.STUDY, DEACTIVATED_STUDY)
    ),
    "admin": lambda: _context(("admin", GrantScope.INSTANCE, None)),
    "interviewer": lambda: _context(("interviewer", GrantScope.STUDY, ACTIVE_STUDY)),
    "admin_before_the_first_study": lambda: _context(
        ("admin", GrantScope.INSTANCE, None), studies=[]
    ),
    "interviewer_of_all_studies_with_only_a_deactivated_study": lambda: _context(
        ("interviewer", GrantScope.ALL_STUDIES, None),
        studies=[StudyState(DEACTIVATED_STUDY, deactivated=True)],
    ),
    "nobody_with_an_open_study": lambda: _context(
        studies=STUDIES + [StudyState(OPEN_STUDY, no_permissions=True)]
    ),
}


def _client(router, context: AccessContext, overrides: dict | None = None) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(AccessDenied, access_denied_handler)
    app.include_router(router, prefix="/api")

    async def fixed_context():
        return context

    app.dependency_overrides[get_access_context] = fixed_context
    app.dependency_overrides.update(overrides or {})
    return TestClient(app, raise_server_exceptions=False)


def _never_called(name: str):
    async def dependency():
        raise AssertionError(f"{name} was resolved although the guard refused the request")

    return dependency


@pytest.mark.parametrize(
    "actor_label",
    [
        "nobody",
        "user_manager",
        "coordinator",
        "exporter",
        "exporter_all",
        "viewer",
        "interviewer_of_deactivated_study",
    ],
)
def test_custom_drug_needs_data_write_on_at_least_one_active_study(actor_label):
    overrides = {
        routes_drug.DrugCRUD.get_crud: _never_called("DrugCRUD"),
        routes_drug.DrugDataSetVersionCRUD.get_crud: _never_called("DrugDataSetVersionCRUD"),
        routes_drug.get_drug_search: _never_called("drug search"),
    }
    client = _client(routes_drug.fast_api_drug_router, CONTEXTS[actor_label](), overrides)
    response = client.post("/api/drug/custom", json={"trade_name": "Never Created"})
    assert response.status_code == 403, response.text
    body = response.json()
    if actor_label == "interviewer_of_deactivated_study":
        assert body["reason"] == "study_deactivated"
        assert body["study_deactivated"] is True
        assert "missing_capability" not in body
    else:
        assert body["reason"] == "missing_capability"
        assert body["missing_capability"] == "data.write"
        assert body["roles_providing_it"] == role_labels_providing(Capability.DATA_WRITE)


class _SearchIndexNotConfigured:
    """Stops the handler right after the guard, before anything is written."""

    def __init__(self):
        self.preflight_calls = 0

    async def _preflight(self):
        self.preflight_calls += 1
        raise SearchEngineNotConfiguredException()


@pytest.mark.parametrize(
    "actor_label",
    [
        "interviewer",
        "study_admin",
        "admin",
        "admin_before_the_first_study",
        "interviewer_of_all_studies_with_only_a_deactivated_study",
        "nobody_with_an_open_study",
    ],
)
def test_interviewer_admin_and_open_study_user_can_create_custom_drug(actor_label):
    search = _SearchIndexNotConfigured()
    overrides = {
        routes_drug.DrugCRUD.get_crud: lambda: None,
        routes_drug.DrugDataSetVersionCRUD.get_crud: lambda: None,
        routes_drug.get_drug_search: lambda: search,
        security.get_current_user: lambda: SimpleNamespace(id=uuid.uuid4()),
    }
    client = _client(routes_drug.fast_api_drug_router, CONTEXTS[actor_label](), overrides)
    response = client.post("/api/drug/custom", json={"trade_name": "Reaches The Handler"})
    # 503 comes from the handler body: the guard let the request through.
    assert response.status_code == 503, response.text
    assert search.preflight_calls == 1


@pytest.mark.parametrize(
    "actor_label", ["user_manager", "coordinator", "study_admin", "exporter_all", "nobody"]
)
def test_manual_drug_db_update_needs_system_manage(actor_label, monkeypatch):
    monkeypatch.setattr(
        routes_drug_db_updater.config, "DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB", True
    )
    triggered = []
    monkeypatch.setattr(
        routes_drug_db_updater.DrugUpdateHandler,
        "trigger_drug_update_active",
        lambda *args, **kwargs: triggered.append(args),
    )
    overrides = {
        routes_drug_db_updater.DrugDataSetVersionCRUD.get_crud: _never_called("dataset CRUD"),
        routes_drug_db_updater.WorkerJobCRUD.get_crud: _never_called("WorkerJobCRUD"),
        security.get_current_user: lambda: SimpleNamespace(id=uuid.uuid4()),
    }
    client = _client(
        routes_drug_db_updater.fast_api_drug_db_updater_router,
        CONTEXTS[actor_label](),
        overrides,
    )
    response = client.put("/api/drug/db/update")
    assert response.status_code == 403, response.text
    assert response.json()["missing_capability"] == "system.manage"
    assert triggered == []


class _RecordingUserCRUD:
    def __init__(self):
        self.created = []
        self.passwords = []
        self.audit_events = []

    async def get_by_user_name_or_email(self, name, raise_exception_if_none=None):
        return SimpleNamespace(id=uuid.uuid4(), user_name=name, deactivated=False)

    async def create(self, user_create, raise_custom_exception_if_exists=None):
        self.created.append(user_create)
        return SimpleNamespace(id=uuid.uuid4(), **user_create.model_dump(exclude={"id"}))

    async def create_with_password(
        self, user_create, password, audit_event, exception_if_exists, actor_is_the_new_user=False
    ):
        user = await self.create(user_create)
        audit_event.target_user_id = user.id
        if actor_is_the_new_user:
            audit_event.actor_user_id = user.id
        self.passwords.append(password)
        self.audit_events.append(audit_event)
        return user

    async def get(self, user_id, show_deactivated=False, raise_exception_if_none=None):
        return User(id=user_id, user_name="target")


class _RecordingUserAuthCRUD:
    def __init__(self, has_basic_login: bool = True):
        self.has_basic_login = has_basic_login
        self.created = []
        self.updated = []

    async def get_basic_auth_source_by_user_id(self, user_id, raise_exception_if_none=None):
        if not self.has_basic_login:
            return None
        return SimpleNamespace(
            id=uuid.uuid4(), user_id=user_id, verify_password=lambda *_, **__: True
        )

    async def get_basic_auth_source_by_user_name(self, user_name, raise_exception_if_none=None):
        return await self.get_basic_auth_source_by_user_id(uuid.uuid4())

    async def create(self, user_auth_create, *args, **kwargs):
        self.created.append(user_auth_create)
        return SimpleNamespace(id=uuid.uuid4())

    async def update(self, user_auth_update, id_=None, *args, **kwargs):
        self.updated.append(user_auth_update)
        return SimpleNamespace(id=id_)


class _RecordingSessionCRUD:
    def __init__(self):
        self.created = []

    async def create(self, session_create):
        self.created.append(session_create)
        return SimpleNamespace(id=uuid.uuid4())


class _NoGrantsCRUD:
    async def list_by_user(self, user_id):
        return []


class _RecordingAuditCRUD:
    def __init__(self):
        self.events = []

    def add_to_transaction(self, event):
        self.events.append(event)

    async def append(self, event):
        self.events.append(event)


def _auth_client(user_crud, user_auth_crud, session_crud=None) -> TestClient:
    app = FastAPI()
    app.include_router(routes_auth.fast_api_auth_base_router, prefix="/api")
    app.dependency_overrides[UserCRUD.get_crud] = lambda: user_crud
    app.dependency_overrides[UserAuthCRUD.get_crud] = lambda: user_auth_crud
    app.dependency_overrides[UserSessionCRUD.get_crud] = lambda: (
        session_crud or _RecordingSessionCRUD()
    )
    return TestClient(app, raise_server_exceptions=False)


def test_token_login_is_refused_when_basic_login_is_disabled(monkeypatch):
    monkeypatch.setattr(routes_auth.config, "AUTH_BASIC_LOGIN_IS_ENABLED", False)
    user_auth_crud, session_crud = _RecordingUserAuthCRUD(), _RecordingSessionCRUD()
    client = _auth_client(_RecordingUserCRUD(), user_auth_crud, session_crud)
    token_login = client.post(
        "/api/auth/basic/login/token", data={"username": "someone", "password": "right"}
    )
    session_login = client.post(
        "/api/auth/basic/login/session", json={"username": "someone", "password": "right"}
    )
    for response in (token_login, session_login):
        assert response.status_code == 401, response.text
        assert response.json() == {"detail": "Login failed"}
    assert user_auth_crud.created == [] and session_crud.created == []


def _register(client: TestClient, password: str, password_repeat: str):
    return client.post(
        "/api/auth/basic/register",
        params={
            "password": password,
            "password_repeat": password_repeat,
            "user_name": "newbie",
            "email": "newbie@test.de",
        },
    )


def test_registration_refuses_mismatching_passwords(monkeypatch):
    monkeypatch.setattr(routes_auth.config, "AUTH_BASIC_LOGIN_IS_ENABLED", True)
    monkeypatch.setattr(routes_auth.config, "AUTH_BASIC_USER_DB_REGISTER_ENABLED", True)
    user_crud, user_auth_crud = _RecordingUserCRUD(), _RecordingUserAuthCRUD()
    response = _register(_auth_client(user_crud, user_auth_crud), "secret-one", "secret-two")
    assert response.status_code == 400, response.text
    assert user_crud.created == [] and user_auth_crud.created == []


def test_self_registration_creates_one_account_and_audits_it(monkeypatch):
    monkeypatch.setattr(routes_auth.config, "AUTH_BASIC_LOGIN_IS_ENABLED", True)
    monkeypatch.setattr(routes_auth.config, "AUTH_BASIC_USER_DB_REGISTER_ENABLED", True)
    user_crud = _RecordingUserCRUD()
    response = _register(
        _auth_client(user_crud, _RecordingUserAuthCRUD()), "same-password-1", "same-password-1"
    )
    assert response.status_code == 200, response.text
    assert len(user_crud.created) == 1
    assert user_crud.passwords == ["same-password-1"]
    [event] = user_crud.audit_events
    assert (event.action, event.actor_kind) == ("user_created", "user")
    assert event.actor_user_id == event.target_user_id is not None
    assert event.details["self_registered"] is True
    assert "same-password-1" not in str(event.details)


@pytest.mark.parametrize("status_code", [401, 403])
def test_logged_in_state_treats_any_auth_refusal_as_logged_out(status_code, monkeypatch):
    async def refusing_auth(**kwargs):
        raise HTTPException(status_code=status_code)

    monkeypatch.setattr(security, "get_current_user_auth", refusing_auth)
    state = asyncio.run(
        security.get_logged_in_state(
            request=None,
            user_session_crud=None,
            user_auth_crud=None,
            user_crud=None,
            api_token=None,
        )
    )
    assert state is False


@pytest.mark.parametrize("has_basic_login", [False, True])
def test_password_set_by_someone_else_is_not_logged(has_basic_login, monkeypatch):
    password = "never-in-a-log-4711"
    records = []
    route_logger = logging.getLogger("password-log-test")
    route_logger.setLevel(logging.DEBUG)
    route_logger.propagate = False
    handler = logging.Handler()
    handler.emit = records.append
    route_logger.addHandler(handler)
    monkeypatch.setattr(routes_user_management, "log", route_logger)
    user_auth_crud = _RecordingUserAuthCRUD(has_basic_login=has_basic_login)
    audit_crud = _RecordingAuditCRUD()
    overrides = {
        UserCRUD.get_crud: lambda: _RecordingUserCRUD(),
        UserAuthCRUD.get_crud: lambda: user_auth_crud,
        AccessGrantCRUD.get_crud: lambda: _NoGrantsCRUD(),
        AccessAuditEventCRUD.get_crud: lambda: audit_crud,
    }
    client = _client(
        routes_user_management.fast_api_user_manage_router, CONTEXTS["admin"](), overrides
    )
    try:
        response = client.put(
            f"/api/user/{uuid.uuid4()}/password",
            data={"new_password": password, "new_password_repeated": password},
        )
    finally:
        route_logger.removeHandler(handler)
    assert response.status_code == 200, response.text
    assert user_auth_crud.created or user_auth_crud.updated
    assert all(password not in record.getMessage() for record in records)
    assert [event.action for event in audit_crud.events] == ["password_set"]
    assert password not in str(audit_crud.events[0].details)


class _FailingAuditCRUD(_RecordingAuditCRUD):
    async def append(self, event):
        raise RuntimeError("audit write failed")


class _OneExportJob:
    def __init__(self, job):
        self.job = job

    async def get_export_job_if_belongs_to_study(
        self, study_id, export_job_id, raise_exception_if_none=None
    ):
        return self.job


def _export_job(state: WorkerJobState, result_path) -> SimpleNamespace:
    finished = state == WorkerJobState.SUCCESS
    return SimpleNamespace(
        id=uuid.uuid4(),
        get_state=lambda: state,
        created_at=NOW,
        run_started_at=NOW if finished else None,
        task_params={"study_id": str(ACTIVE_STUDY), "format_": "csv"},
        last_result=str(result_path),
    )


class _RecordingExportJobCRUD:
    def __init__(self):
        self.created = []

    async def create(self, job_create):
        self.created.append(job_create)
        return _export_job(WorkerJobState.QUEUED, result_path=None)


def test_export_creation_is_recorded_with_the_study_key():
    context = CONTEXTS["exporter"]()
    context.user = SimpleNamespace(id=context.user_id)
    job_crud = _RecordingExportJobCRUD()
    audit_crud = _RecordingAuditCRUD()
    overrides = {
        WorkerJobCRUD.get_crud: lambda: job_crud,
        AccessAuditEventCRUD.get_crud: lambda: audit_crud,
        get_study_of_path: lambda: Study(
            id=ACTIVE_STUDY, display_name="Exportstudie", key="exportstudie"
        ),
    }
    client = _client(routes_export.fast_api_export_router, context, overrides)
    response = client.post(f"/api/study/{ACTIVE_STUDY}/export", params={"format": "json"})
    assert response.status_code == 200, response.text
    (event,) = audit_crud.events
    assert event.action == "export_created"
    assert event.details == {
        "export_job_id": str(job_crud.created[0].id),
        "format": "json",
        "study_key": "exportstudie",
    }


@pytest.mark.parametrize("case", ["queued", "finished", "audit_write_fails", "file_missing"])
def test_export_download_is_never_served_without_its_audit_entry(case, tmp_path):
    export_file = tmp_path / "export.csv"
    if case != "file_missing":
        export_file.write_text("proband,drug\nsecret-proband,x\n")
    state = WorkerJobState.QUEUED if case == "queued" else WorkerJobState.SUCCESS
    job = _export_job(state, export_file)
    audit_crud = _FailingAuditCRUD() if case == "audit_write_fails" else _RecordingAuditCRUD()
    overrides = {
        WorkerJobCRUD.get_crud: lambda: _OneExportJob(job),
        AccessAuditEventCRUD.get_crud: lambda: audit_crud,
        get_study_of_path: lambda: Study(
            id=ACTIVE_STUDY, display_name="Exportstudie", key="exportstudie"
        ),
    }
    client = _client(routes_export.fast_api_export_router, CONTEXTS["exporter"](), overrides)
    response = client.get(f"/api/study/{ACTIVE_STUDY}/export/{job.id}/download")
    if case == "queued":
        assert response.status_code == 425
        assert audit_crud.events == []
    elif case == "finished":
        assert response.status_code == 200, response.text
        assert "secret-proband" in response.text
        assert [event.action for event in audit_crud.events] == ["export_downloaded"]
    elif case == "file_missing":
        # A cleaned up export cache must not leave a download in the log that never happened.
        assert response.status_code == 404, response.text
        assert "nicht mehr vorhanden" in response.json()["detail"]
        assert audit_crud.events == []
    else:
        assert response.status_code == 500
        assert "secret-proband" not in response.text


class _NoGrantsReachingTheStudyCRUD:
    async def list_reaching_study_with_users(self, study_id, now):
        return []


def test_study_access_list_says_rows_of_an_open_study_are_taken_back_by_closing_it():
    context = _context(
        ("study_admin", GrantScope.STUDY, OPEN_STUDY),
        studies=STUDIES + [StudyState(OPEN_STUDY, no_permissions=True)],
    )
    overrides = {AccessGrantCRUD.get_crud: lambda: _NoGrantsReachingTheStudyCRUD()}
    client = _client(routes_access.fast_api_access_router, context, overrides)
    response = client.get(f"/api/study/{OPEN_STUDY}/access")
    assert response.status_code == 200, response.text
    open_rows = [row for row in response.json()["items"] if row["source"] == "open_access"]
    assert sorted(row["role"] for row in open_rows) == ["exporter", "interviewer"]
    for row in open_rows:
        assert row["revocable_by_me"] is False
        assert row["not_revocable_reason"] == "open_access"
