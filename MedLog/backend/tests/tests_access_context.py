"""The access context loads the grants of the user and the study states per request.

Runs against a throwaway database (`isolated_db`), no live server.
"""

import asyncio
import datetime
import uuid

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from isolated_db import isolated_db  # noqa: F401
from medlogserver.access.capabilities import Capability
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.access.context import (
    AccessContext,
    get_access_context,
    load_access_context,
)

pytestmark = pytest.mark.no_live_server

NOW = datetime.datetime(2026, 12, 14, 12, 0, 0)


async def _seed(session, *, user_deactivated=False):
    from medlogserver.model.access_grant import AccessGrant
    from medlogserver.model.study import Study
    from medlogserver.model.user import User

    user = User(id=uuid.uuid4(), user_name="context-user", deactivated=user_deactivated)
    other = User(id=uuid.uuid4(), user_name="other-user")
    studies = {
        name: Study(
            id=uuid.uuid4(),
            display_name=f"Context {name}",
            no_permissions=name == "open",
            deactivated=name == "old",
        )
        for name in ("granted", "expired", "open", "old", "foreign")
    }
    session.add_all([user, other, *studies.values()])
    await session.commit()

    def grant(user_id, role, study=None, scope="study", expires_at=None):
        return AccessGrant(
            user_id=user_id,
            role=role,
            scope=scope,
            study_id=study.id if study else None,
            source="manual",
            expires_at=expires_at,
        )

    session.add_all(
        [
            grant(user.id, "interviewer", studies["granted"]),
            grant(
                user.id,
                "study_admin",
                studies["expired"],
                expires_at=NOW - datetime.timedelta(minutes=1),
            ),
            grant(user.id, "interviewer", studies["old"]),
            grant(user.id, "user_manager", scope="instance"),
            # somebody else's grant must not leak into this context
            grant(other.id, "study_admin", studies["foreign"]),
        ]
    )
    await session.commit()
    return user, {name: study.id for name, study in studies.items()}


def test_access_context_resolves_the_grants_of_the_user(isolated_db):
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            user, studies = await _seed(session)
            context = await load_access_context(
                AccessGrantCRUD(session),
                StudyCRUD(session),
                user,
                now=NOW,
            )
            return context, studies

    context, studies = asyncio.run(scenario())
    access = context.access
    assert context.study_name(studies["granted"]) == "Context granted"
    assert access.has_study(Capability.DATA_WRITE, studies["granted"])
    # the user manager role lets the user see every study, but not its data
    assert access.has_global(Capability.USER_MANAGE)
    assert access.can_view_study(studies["foreign"])
    assert not access.has_study(Capability.DATA_READ, studies["foreign"])
    # expired grant: only the user manager's view remains
    assert not access.has_study(Capability.DATA_MANAGE, studies["expired"])
    # open study: interviewer and exporter for everybody
    assert access.has_study(Capability.DATA_WRITE, studies["open"])
    # deactivated study: data.write is held back
    assert not access.has_study(Capability.DATA_WRITE, studies["old"])
    assert access.is_suppressed_by_deactivation(Capability.DATA_WRITE, studies["old"])


def test_access_context_of_a_deactivated_user_is_empty(isolated_db):
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            user, studies = await _seed(session, user_deactivated=True)
            return await load_access_context(
                AccessGrantCRUD(session),
                StudyCRUD(session),
                user,
                now=NOW,
            ), studies

    context, studies = asyncio.run(scenario())
    assert not context.access.has_global(Capability.USER_MANAGE)
    assert context.access.visible_study_ids() == []


def test_access_context_dependency_uses_the_authenticated_user(isolated_db):
    from medlogserver.api.auth.security import get_current_user
    from medlogserver.db._session import get_async_session_context

    async def seed():
        async with get_async_session_context() as session:
            return await _seed(session)

    user, studies = asyncio.run(seed())

    app = FastAPI()

    @app.get("/probe")
    async def probe(context: AccessContext = Depends(get_access_context)):
        return {
            "user_id": str(context.user_id),
            "can_write": context.access.has_study(Capability.DATA_WRITE, studies["granted"]),
        }

    app.dependency_overrides[get_current_user] = lambda: user
    with TestClient(app) as client:
        body = client.get("/probe").json()
    assert body == {"user_id": str(user.id), "can_write": True}


def test_grant_table_refuses_duplicates_and_scope_mismatch(isolated_db):
    """The model schema (create_all) enforces what the migration creates."""
    from sqlalchemy.exc import IntegrityError

    from medlogserver.db._session import get_async_session_context
    from medlogserver.model.access_grant import AccessGrant

    async def scenario():
        async with get_async_session_context() as session:
            user, studies = await _seed(session)
            user_id = user.id  # a rollback expires the ORM objects
            study = studies["granted"]  # holds a manual interviewer grant already

            async def insert(**values):
                row = dict(
                    user_id=user_id,
                    role="interviewer",
                    scope="study",
                    study_id=study,
                    source="manual",
                )
                row.update(values)
                session.add(AccessGrant(**row))
                try:
                    await session.commit()
                    return True
                except IntegrityError:
                    await session.rollback()
                    return False

            return [
                await insert(),  # duplicate study grant
                await insert(source="oidc:test-idp"),  # same role, other source
                await insert(role="user_manager", scope="instance", study_id=None),
                await insert(role="viewer", scope="study", study_id=None),
                await insert(role="viewer", scope="all_studies"),  # with a study
            ]

    assert asyncio.run(scenario()) == [False, True, False, False, False]
