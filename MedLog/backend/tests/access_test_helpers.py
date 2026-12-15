"""Helpers for the live access tests of the routes: actors, grants, requests, refusals.

Roles without an equivalent in the old permission storage (exporter, study coordinator,
all-studies grants) can only be given by writing an `access_grant` row. The live server
reads the same database and loads grants per request, so a row is effective at once.

Every request names its actor explicitly. `utils.req` falls back to the admin token when no
token is passed, which would turn a forgotten argument into a silently passing negative test.
"""

import asyncio
import datetime
import os
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import requests
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession

from medlogserver.access.errors import role_labels_providing
from utils import (
    authorize_for_access_token,
    create_test_user,
    get_access_token,
    get_medlogserver_base_url,
    medlogserver_config,
    req,
)

PASSWORD = "access-test-pw-4711"


@dataclass(frozen=True)
class Actor:
    label: str
    user_id: Optional[uuid.UUID]
    token: Optional[str]
    user_name: Optional[str] = None


ANONYMOUS = Actor(label="anonymous", user_id=None, token=None)


def unique_name(label: str) -> str:
    """Names stay unique on a kept SQLite database across runs."""
    return f"{label}-{uuid.uuid4().hex[:8]}"


def admin_actor() -> Actor:
    return Actor(label="admin", user_id=None, token=get_access_token())


def create_actor(label: str) -> Actor:
    user_name = unique_name(f"access-{label}")
    user = create_test_user(user_name=user_name, password=PASSWORD, email=f"{user_name}@test.de")
    token = authorize_for_access_token(username=user_name, pw=PASSWORD)
    return Actor(label=label, user_id=user.id, token=token, user_name=user_name)


def login_status(user_name: str, password: str) -> int:
    """Status of a basic token login, without keeping the token."""
    response = requests.post(
        f"{get_medlogserver_base_url()}/api/auth/basic/login/token",
        data={"username": user_name, "password": password},
        timeout=30,
    )
    return response.status_code


async def _update_user_columns(user_id: uuid.UUID, values: Dict[str, Any]) -> None:
    from medlogserver.model.user import User

    engine = create_async_engine(os.environ["SQL_DATABASE_URL"], poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session:
            user = await session.get(User, uuid.UUID(str(user_id)))
            for column, value in values.items():
                setattr(user, column, value)
            session.add(user)
            await session.commit()
    finally:
        await engine.dispose()


def set_user_columns_directly(actor: Actor, **values: Any) -> None:
    """For account states no API sets yet, e.g. an OIDC login history."""
    asyncio.run(_update_user_columns(actor.user_id, values))


async def _insert_grant(values: Dict[str, Any]) -> uuid.UUID:
    from medlogserver.model.access_grant import AccessGrant

    engine = create_async_engine(os.environ["SQL_DATABASE_URL"], poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session:
            grant = AccessGrant(**values)
            # read before the commit, which expires the object
            grant_id = grant.id
            session.add(grant)
            await session.commit()
            return grant_id
    finally:
        await engine.dispose()


def grant_role_directly(
    actor: Actor,
    role: str,
    scope: str = "study",
    study_id: Optional[uuid.UUID] = None,
    expires_at: Optional[datetime.datetime] = None,
    source: str = "manual",
) -> uuid.UUID:
    """Store a grant without the API (any source, any expiry). Returns the grant id."""
    return asyncio.run(
        _insert_grant(
            dict(
                user_id=actor.user_id,
                role=role,
                scope=scope,
                study_id=study_id,
                source=source,
                expires_at=expires_at,
            )
        )
    )


async def _select_audit_events(filters: Dict[str, Any]) -> List[Dict[str, Any]]:
    from sqlmodel import select

    from medlogserver.model.access_grant import AccessAuditEvent

    engine = create_async_engine(os.environ["SQL_DATABASE_URL"], poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session:
            query = select(AccessAuditEvent).order_by(AccessAuditEvent.at)
            for column, value in filters.items():
                query = query.where(getattr(AccessAuditEvent, column) == value)
            return [event.model_dump() for event in (await session.exec(query)).all()]
    finally:
        await engine.dispose()


def list_audit_events(**filters: Any) -> List[Dict[str, Any]]:
    """Audit events read straight from the database, oldest first, filtered by column."""
    return asyncio.run(_select_audit_events(filters))


def utc_now() -> datetime.datetime:
    """Naive UTC, the way MedLog stores datetimes."""
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def give_old_study_flags(actor: Actor, study_id: uuid.UUID, **flags: bool) -> None:
    """Study rights through the old permission route (as admin)."""
    req(f"api/study/{study_id}/permissions/{actor.user_id}", method="put", b=flags)


def give_old_user_manager_role(actor: Actor) -> None:
    """The user manager role in the old role storage (`user.roles`); no API sets it any more."""
    set_user_columns_directly(actor, roles=[medlogserver_config.USERMANAGER_ROLE_NAME])


def give_old_admin_role(actor: Actor) -> None:
    set_user_columns_directly(actor, roles=[medlogserver_config.ADMIN_ROLE_NAME])


def call(
    actor: Actor,
    method: str,
    path: str,
    body: Any = None,
    query: Optional[Dict[str, Any]] = None,
) -> requests.Response:
    headers = {"Authorization": f"Bearer {actor.token}"} if actor.token else {}
    return requests.request(
        method,
        f"{get_medlogserver_base_url()}/{path.lstrip('/')}",
        json=body,
        params=query,
        headers=headers,
        timeout=30,
    )


def assert_status(response: requests.Response, status: int, context: str = "") -> Any:
    assert response.status_code == status, (
        f"{context}: expected {status}, got {response.status_code}: {response.text[:500]}"
    )
    if response.headers.get("content-type", "").startswith("application/json"):
        return response.json()
    return response.content


def assert_refused(
    response: requests.Response,
    reason: str,
    missing_capability: Optional[str] = None,
    study_name: Optional[str] = None,
    status: int = 403,
    context: str = "",
) -> Dict[str, Any]:
    """A refusal with a reason the client can explain (403 by default)."""
    body = assert_status(response, status, context)
    assert body["reason"] == reason, f"{context}: {body}"
    assert body["detail"], f"{context}: refusal without detail"
    if missing_capability is not None:
        assert body["missing_capability"] == missing_capability, f"{context}: {body}"
        assert body["roles_providing_it"] == role_labels_providing(missing_capability), body
    if study_name is not None:
        assert study_name in body["detail"], f"{context}: {body['detail']}"
    return body


def assert_not_found(response: requests.Response, context: str = "") -> None:
    """The answer for a missing object and for one the caller may not see."""
    assert_status(response, 404, context)


_drug_id_cache: Dict[str, str] = {}


def intake_body() -> Dict[str, Any]:
    """A valid intake of the dummy drug set."""
    if "id" not in _drug_id_cache:
        items = req("api/drug/search", q={"search_term": "Test2Drug"})["items"]
        assert items, "the dummy drug 'Test2Drug' is not in the drug index"
        _drug_id_cache["id"] = items[0]["drug"]["id"]
    return {
        "drug_id": _drug_id_cache["id"],
        "intake_start_date": "2024-01-01",
        "consumed_meds_today": "No",
        "as_needed_dose_unit": None,
    }


async def _move_interview_created_at(interview_id: uuid.UUID, hours_ago: float) -> None:
    from medlogserver.model.interview import Interview

    engine = create_async_engine(os.environ["SQL_DATABASE_URL"], poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session:
            interview = await session.get(Interview, uuid.UUID(str(interview_id)))
            interview.created_at = datetime.datetime.now(datetime.UTC).replace(
                tzinfo=None
            ) - datetime.timedelta(hours=hours_ago)
            session.add(interview)
            await session.commit()
    finally:
        await engine.dispose()


def pretend_interview_was_entered_hours_ago(interview_id: uuid.UUID, hours_ago: float) -> None:
    asyncio.run(_move_interview_created_at(interview_id, hours_ago))
