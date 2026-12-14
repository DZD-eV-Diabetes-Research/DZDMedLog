"""Which accounts only administrators may change, in-process.

The grants come from a fake CRUD and from the old roles of the user, so neither a server nor a
database is needed.
"""

import asyncio
import datetime
import uuid
from types import SimpleNamespace

import pytest

from medlogserver.access.accounts import is_privileged_account
from medlogserver.access.roles import GrantScope, GrantSource
from medlogserver.config import Config
from medlogserver.model.user import User

pytestmark = pytest.mark.no_live_server

ADMIN_ROLE_NAME = Config().ADMIN_ROLE_NAME
LONG_AGO = datetime.datetime(2000, 1, 1)


class _StoredGrantsCRUD:
    def __init__(self, *grants):
        self.grants = grants

    async def list_by_user(self, user_id):
        return list(self.grants)


def _stored_grant(role: str, scope: GrantScope, expires_at=None, study_id=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=role,
        scope=scope,
        source=GrantSource.MANUAL,
        study_id=study_id,
        expires_at=expires_at,
    )


def _user(roles=(), deactivated=False) -> User:
    return User(id=uuid.uuid4(), user_name="target", roles=list(roles), deactivated=deactivated)


def _is_privileged(user: User, *stored_grants) -> bool:
    return asyncio.run(is_privileged_account(_StoredGrantsCRUD(*stored_grants), user))


@pytest.mark.parametrize("deactivated", [False, True])
def test_account_with_old_admin_role_stays_privileged_when_deactivated(deactivated):
    assert _is_privileged(_user(roles=[ADMIN_ROLE_NAME], deactivated=deactivated))


@pytest.mark.parametrize(
    "role, scope",
    [
        ("admin", GrantScope.INSTANCE),
        ("study_coordinator", GrantScope.INSTANCE),
        ("exporter", GrantScope.ALL_STUDIES),
    ],
)
def test_account_with_a_grant_beyond_single_studies_stays_privileged_when_deactivated(role, scope):
    assert _is_privileged(_user(deactivated=True), _stored_grant(role, scope))


def test_account_with_only_an_expired_global_grant_is_not_privileged():
    expired = _stored_grant("admin", GrantScope.INSTANCE, expires_at=LONG_AGO)
    assert not _is_privileged(_user(deactivated=True), expired)


def test_account_with_only_study_grants_is_not_privileged():
    study_grant = _stored_grant("study_admin", GrantScope.STUDY, study_id=uuid.uuid4())
    assert not _is_privileged(_user(), study_grant)
