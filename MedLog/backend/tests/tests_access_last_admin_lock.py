"""The last-admin rule holds when two admins take each other's role away at the same moment.

Each request counts the remaining administrators and then changes something. Without a lock
both requests still see the other admin and both pass. The admin grants are locked first and
the count comes after the lock, in the transaction that stores the change.

The concurrent request is simulated: it commits in its own session right before this request
takes the lock, the latest moment the lock still lets it through.
"""

import asyncio
import sqlite3

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from access_instance import Instance, assert_reason
from isolated_db import isolated_db  # noqa: F401
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.model.access_grant import AccessGrant
from medlogserver.model.user import User

pytestmark = pytest.mark.no_live_server


def _commit_concurrent_change_before_lock(monkeypatch, concurrent_change):
    """Run `concurrent_change(session)` in another session and commit it, right before this
    request locks the admin grants."""
    from medlogserver.db._session import get_async_session_context

    lock_admin_grants = AccessGrantCRUD.lock_grants_of_role_until_commit
    calls = []

    async def commit_concurrent_change_then_lock(self, role, scope):
        calls.append(role)
        async with get_async_session_context() as other_session:
            await concurrent_change(other_session)
            await other_session.commit()
        await lock_admin_grants(self, role, scope)

    monkeypatch.setattr(
        AccessGrantCRUD, "lock_grants_of_role_until_commit", commit_concurrent_change_then_lock
    )
    return calls


def test_two_admins_revoking_each_others_admin_role_leave_one_admin(isolated_db, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("first")
    grant_of_first = instance.grant("first", "admin")
    instance.add_user("second")
    grant_of_second = instance.grant("second", "admin")

    async def second_revokes_the_role_of_first(session):
        await session.delete(await session.get(AccessGrant, grant_of_first))

    lock_calls = _commit_concurrent_change_before_lock(
        monkeypatch, second_revokes_the_role_of_first
    )
    response = instance.delete_grant("first", grant_of_second)

    assert lock_calls == ["admin"], "the revocation must lock the admin grants"
    assert_reason(response, 409, "last_admin")
    assert instance.grant_ids() == {grant_of_second}
    assert instance.audit_events() == []


def test_two_admins_deactivating_each_other_leave_one_admin(isolated_db, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("first")
    instance.grant("first", "admin")
    instance.add_user("second")
    instance.grant("second", "admin")
    first_id = instance.users["first"].id

    async def second_deactivates_first(session):
        first = await session.get(User, first_id)
        first.deactivated = True
        session.add(first)

    lock_calls = _commit_concurrent_change_before_lock(monkeypatch, second_deactivates_first)
    response = instance.put_deactivated("first", "second", True)

    assert lock_calls == ["admin"], "the deactivation must lock the admin grants"
    assert_reason(response, 409, "last_admin")
    assert instance.stored_user("second").deactivated is False
    assert instance.audit_events() == []


def _try_to_lock_admin_grants_without_waiting(isolated_db) -> None:
    """Raise at once if another transaction holds the admin grant lock."""
    if isolated_db.is_postgres:

        async def lock_with_nowait():
            async with isolated_db.engine.connect() as connection:
                await connection.execute(
                    select(AccessGrant.id)
                    .where(AccessGrant.role == "admin", AccessGrant.scope == "instance")
                    .with_for_update(nowait=True)
                )
                await connection.rollback()

        asyncio.run(lock_with_nowait())
        return
    connection = sqlite3.connect(make_url(isolated_db.url).database, timeout=0)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.rollback()
    finally:
        connection.close()


def test_admin_grant_lock_holds_other_writers_off_until_the_transaction_ends(
    isolated_db, monkeypatch
):
    instance = Instance(monkeypatch)
    instance.add_user("admin")
    instance.grant("admin", "admin")

    async def lock_and_check_that_others_must_wait():
        async with isolated_db.engine.connect() as connection:
            session = AsyncSession(bind=connection)
            await AccessGrantCRUD(session).lock_grants_of_role_until_commit("admin", "instance")
            # the other writer runs in a thread: this event loop must not block on it
            with pytest.raises((sqlite3.OperationalError, sa.exc.DBAPIError)):
                await asyncio.to_thread(_try_to_lock_admin_grants_without_waiting, isolated_db)
            await session.rollback()
            await session.close()

    asyncio.run(lock_and_check_that_others_must_wait())
    _try_to_lock_admin_grants_without_waiting(isolated_db)
