"""A small MedLog instance in-process, for access rules that the live server can not set up.

The real routers run in a FastAPI app on a throwaway database (`isolated_db`); the logged in
user is chosen per request. The live server always has its bootstrap administrator and runs in
`mixed` mode, so rules about the last administrator or another access management mode are
tested here.
"""

import asyncio
import datetime
import json
import uuid
from typing import Optional

from fastapi import FastAPI
from fastapi.testclient import TestClient

from medlogserver.access.errors import AccessDenied, access_denied_handler
from medlogserver.access.mode import AccessManagementMode
from medlogserver.api.auth.security import get_current_user, get_current_user_by_session
from medlogserver.api.routes import (
    routes_access,
    routes_auth,
    routes_export,
    routes_study,
    routes_user,
    routes_user_management,
)


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def assert_reason(response, status: int, reason: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["reason"] == reason, response.json()
    assert response.json()["detail"]


# idp mode refuses to start without a group mapping, so the instance brings one along.
PROVIDER_WITH_A_MAPPING = {
    "PROVIDER_DISPLAY_NAME": "Instance IdP",
    "CONFIGURATION_ENDPOINT": "http://idp.invalid/.well-known/openid-configuration",
    "CLIENT_ID": "medlog",
    "CLIENT_SECRET": "secret",
    "ROLE_MAPPING": {"instance-admins": ["admin"]},
}


def _set_access_management_mode_in_environment(monkeypatch, mode: AccessManagementMode) -> None:
    """Everything that derives the mode besides the patched route reads the configuration
    itself, for example the `access` command line."""
    monkeypatch.delenv("DISABLE_UI_PERMISSION_MANAGEMENT", raising=False)
    monkeypatch.setenv("ACCESS_MANAGEMENT_MODE", str(mode))
    if mode == AccessManagementMode.IDP:
        monkeypatch.setenv("AUTH_OIDC_PROVIDERS", json.dumps([PROVIDER_WITH_A_MAPPING]))
        monkeypatch.setenv("AUTH_OIDC_TOKEN_STORAGE_SECRET", "instance-storage-secret")
    elif mode == AccessManagementMode.UI:
        # The live suite's provider maps groups, which ui mode refuses.
        monkeypatch.delenv("AUTH_OIDC_PROVIDERS", raising=False)


class Instance:
    """Users, studies and grants in the throwaway database, and requests as one of the users."""

    def __init__(self, monkeypatch, mode: AccessManagementMode = AccessManagementMode.MIXED):
        self.users = {}
        self.study_id = None
        monkeypatch.setattr(routes_access, "get_access_management_mode", lambda: mode)
        _set_access_management_mode_in_environment(monkeypatch, mode)
        self.app = FastAPI()
        self.app.add_exception_handler(AccessDenied, access_denied_handler)
        # Same order as the real app: `/user/me/...` before `/user/{user_id}/...`.
        for router in (
            routes_auth.fast_api_auth_base_router,
            routes_user.fast_api_user_self_service_router,
            routes_access.fast_api_access_router,
            routes_user_management.fast_api_user_manage_router,
            routes_study.fast_api_study_router,
            routes_export.fast_api_export_router,
        ):
            self.app.include_router(router, prefix="/api")
        self.client = TestClient(self.app)
        self.client_without_raise = TestClient(self.app, raise_server_exceptions=False)

    def _run(self, coroutine):
        return asyncio.run(coroutine)

    async def _in_session(self, work):
        from medlogserver.db._session import get_async_session_context

        async with get_async_session_context() as session:
            return await work(session)

    def add_user(self, name: str, deactivated: bool = False, display_name: Optional[str] = None):
        from medlogserver.model.user import User

        async def insert(session):
            user = User(user_name=name, deactivated=deactivated, display_name=display_name)
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user

        self.users[name] = self._run(self._in_session(insert))
        return self.users[name]

    def add_study(self, display_name: str = "Rules study", no_permissions: bool = False):
        from medlogserver.model.study import Study

        async def insert(session):
            study = Study(display_name=display_name, no_permissions=no_permissions)
            session.add(study)
            await session.commit()
            return study.id

        self.study_id = self._run(self._in_session(insert))
        return self.study_id

    def add_worker_job(
        self,
        task_name: str,
        task_params: dict,
        tags: list,
        created_at: datetime.datetime,
        last_error: Optional[str] = None,
    ) -> uuid.UUID:
        from medlogserver.model.worker_job import WorkerJob

        async def insert(session):
            job = WorkerJob(
                task_name=task_name,
                task_params=task_params,
                tags=tags,
                created_at=created_at,
                last_error=last_error,
            )
            session.add(job)
            await session.commit()
            return job.id

        return self._run(self._in_session(insert))

    def grant(
        self,
        name: str,
        role: str,
        scope: str = "instance",
        source: str = "manual",
        expires_at: Optional[datetime.datetime] = None,
    ) -> uuid.UUID:
        from medlogserver.model.access_grant import AccessGrant

        async def insert(session):
            grant = AccessGrant(
                user_id=self.users[name].id,
                role=role,
                scope=scope,
                study_id=self.study_id if scope == "study" else None,
                source=source,
                expires_at=expires_at,
            )
            session.add(grant)
            await session.commit()
            return grant.id

        return self._run(self._in_session(insert))

    def add_password(self, name: str, password: str) -> None:
        from medlogserver.db.user_auth import UserAuthCRUD
        from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuthCreate

        async def insert(session):
            await UserAuthCRUD(session).create(
                UserAuthCreate(
                    user_id=self.users[name].id,
                    auth_source_type=AllowedAuthSchemeType.basic,
                    basic_password=password,
                )
            )

        self._run(self._in_session(insert))

    def add_api_token(self, name: str) -> uuid.UUID:
        token_id, _ = self.add_managed_api_token(name)
        return token_id

    def add_managed_api_token(self, name: str, token_scope=None) -> tuple[uuid.UUID, str]:
        """A token of the token management, with the full rights of its owner unless
        `token_scope` (a `TokenScope`) restricts it. Its id and the plain token to send as
        `Authorization: Bearer`. Requests sent with it run the real login check: do not
        combine them with `as_user`, which replaces that check."""
        from medlogserver.db.user_auth import UserAuthCRUD
        from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuthCreate

        async def insert(session):
            token = UserAuthCreate(
                user_id=self.users[name].id,
                auth_source_type=AllowedAuthSchemeType.api_token,
                api_token_name="rules test",
                scope=token_scope.to_stored() if token_scope is not None else None,
            )
            token.generate_api_token()
            return (await UserAuthCRUD(session).create(token)).id, token.get_api_token()

        return self._run(self._in_session(insert))

    def password_is_valid(self, name: str, password: str) -> bool:
        from medlogserver.db.user_auth import UserAuthCRUD

        async def check(session):
            login = await UserAuthCRUD(session).get_basic_auth_source_by_user_id(
                self.users[name].id
            )
            return login is not None and login.verify_password(password)

        return self._run(self._in_session(check))

    def api_token_ids(self, name: str) -> set:
        from medlogserver.db.user_auth import UserAuthCRUD

        async def query(session):
            tokens = await UserAuthCRUD(session).list_api_tokens_by_user_id(self.users[name].id)
            return {token.id for token in tokens}

        return self._run(self._in_session(query))

    def stored_user(self, name: str):
        from sqlmodel import select

        from medlogserver.model.user import User

        async def query(session):
            return (await session.exec(select(User).where(User.user_name == name))).one_or_none()

        return self._run(self._in_session(query))

    def stored_study(self):
        from sqlmodel import select

        from medlogserver.model.study import Study

        async def query(session):
            return (await session.exec(select(Study).where(Study.id == self.study_id))).one()

        return self._run(self._in_session(query))

    def study_display_names(self) -> set:
        from sqlmodel import select

        from medlogserver.model.study import Study

        async def query(session):
            return set((await session.exec(select(Study.display_name))).all())

        return self._run(self._in_session(query))

    def export_job_ids(self) -> set:
        from sqlmodel import select

        from medlogserver.model.worker_job import WorkerJob

        async def query(session):
            return set((await session.exec(select(WorkerJob.id))).all())

        return self._run(self._in_session(query))

    def grant_ids(self) -> set:
        from sqlmodel import select

        from medlogserver.model.access_grant import AccessGrant

        async def query(session):
            return set((await session.exec(select(AccessGrant.id))).all())

        return self._run(self._in_session(query))

    def add_audit_event(self, action: str, at: datetime.datetime) -> uuid.UUID:
        """An event written straight into the database, for tests of reading the log."""
        from medlogserver.model.access_grant import AccessAuditEvent

        async def insert(session):
            event = AccessAuditEvent(at=at, actor_kind="system", action=action)
            session.add(event)
            await session.commit()
            return event.id

        return self._run(self._in_session(insert))

    def audit_events(self) -> list:
        from sqlmodel import select

        from medlogserver.model.access_grant import AccessAuditEvent

        async def query(session):
            return list((await session.exec(select(AccessAuditEvent))).all())

        return self._run(self._in_session(query))

    def as_user(self, name: str, raise_server_exceptions: bool = True) -> TestClient:
        user = self.users[name]
        self.app.dependency_overrides[get_current_user] = lambda: user
        self.app.dependency_overrides[get_current_user_by_session] = lambda: user
        return self.client if raise_server_exceptions else self.client_without_raise

    def post_grant(self, caller: str, target: str, role: str, scope="instance", **extra):
        body = {"user_id": str(self.users[target].id), "role": role, "scope": scope, **extra}
        if scope == "study":
            body["study_id"] = str(self.study_id)
        if isinstance(body.get("expires_at"), datetime.datetime):
            body["expires_at"] = body["expires_at"].isoformat()
        return self.as_user(caller).post("/api/access/grants", json=body)

    def delete_grant(self, caller: str, grant_id: uuid.UUID):
        return self.as_user(caller).delete(f"/api/access/grants/{grant_id}")

    def put_deactivated(self, caller: str, target: str, deactivated: bool, **client_options):
        return self.as_user(caller, **client_options).put(
            f"/api/user/{self.users[target].id}/deactivated", json={"deactivated": deactivated}
        )
