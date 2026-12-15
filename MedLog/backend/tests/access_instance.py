"""A small MedLog instance in-process, for access rules that the live server can not set up.

The real routers run in a FastAPI app on a throwaway database (`isolated_db`); the logged in
user is chosen per request. The live server always has its bootstrap administrator and runs in
`mixed` mode, so rules about the last administrator or another access management mode are
tested here.
"""

import asyncio
import datetime
import uuid
from typing import Optional

from fastapi import FastAPI
from fastapi.testclient import TestClient

from medlogserver.access.errors import AccessDenied, access_denied_handler
from medlogserver.access.mode import AccessManagementMode
from medlogserver.api.auth.security import get_current_user
from medlogserver.api.routes import routes_access, routes_user_management


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def assert_reason(response, status: int, reason: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["reason"] == reason, response.json()
    assert response.json()["detail"]


class Instance:
    """Users, studies and grants in the throwaway database, and requests as one of the users."""

    def __init__(self, monkeypatch, mode: AccessManagementMode = AccessManagementMode.MIXED):
        self.users = {}
        self.study_id = None
        monkeypatch.setattr(routes_access, "get_access_management_mode", lambda: mode)
        # Everything else that derives the mode reads the setting itself.
        monkeypatch.setenv(
            "DISABLE_UI_PERMISSION_MANAGEMENT", str(mode == AccessManagementMode.IDP).lower()
        )
        self.app = FastAPI()
        self.app.add_exception_handler(AccessDenied, access_denied_handler)
        self.app.include_router(routes_access.fast_api_access_router, prefix="/api")
        self.app.include_router(routes_user_management.fast_api_user_manage_router, prefix="/api")
        self.client = TestClient(self.app)
        self.client_without_raise = TestClient(self.app, raise_server_exceptions=False)

    def _run(self, coroutine):
        return asyncio.run(coroutine)

    async def _in_session(self, work):
        from medlogserver.db._session import get_async_session_context

        async with get_async_session_context() as session:
            return await work(session)

    def add_user(self, name: str, deactivated: bool = False, roles=None):
        from medlogserver.model.user import User

        async def insert(session):
            user = User(user_name=name, deactivated=deactivated, roles=roles or [])
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user

        self.users[name] = self._run(self._in_session(insert))
        return self.users[name]

    def add_study(self):
        from medlogserver.model.study import Study

        async def insert(session):
            study = Study(display_name="Rules study")
            session.add(study)
            await session.commit()
            return study.id

        self.study_id = self._run(self._in_session(insert))
        return self.study_id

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

    def grant_ids(self) -> set:
        from sqlmodel import select

        from medlogserver.model.access_grant import AccessGrant

        async def query(session):
            return set((await session.exec(select(AccessGrant.id))).all())

        return self._run(self._in_session(query))

    def audit_events(self) -> list:
        from sqlmodel import select

        from medlogserver.model.access_grant import AccessAuditEvent

        async def query(session):
            return list((await session.exec(select(AccessAuditEvent))).all())

        return self._run(self._in_session(query))

    def as_user(self, name: str, raise_server_exceptions: bool = True) -> TestClient:
        user = self.users[name]
        self.app.dependency_overrides[get_current_user] = lambda: user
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
