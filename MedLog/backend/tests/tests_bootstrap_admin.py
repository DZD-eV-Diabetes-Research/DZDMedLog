"""The administrator account from the configuration (`ADMIN_USER_NAME`) at every start."""

import asyncio
import logging

import pytest
from sqlmodel import select

from isolated_db import isolated_database, isolated_db  # noqa: F401
from medlogserver.access.bootstrap_admin import ensure_bootstrap_admin
from medlogserver.config import Config

pytestmark = pytest.mark.no_live_server

PASSWORD = "bootstrap-password-4711"


@pytest.fixture
def sqlite_database(request, tmp_path, monkeypatch):
    """One SQLite variant for the rules that do not depend on the database."""
    with isolated_database("sqlite_fk_on", request, tmp_path, monkeypatch) as sqlite_database:
        yield sqlite_database


def bootstrap_config(user_name: str = "admin", password: str = PASSWORD) -> Config:
    return Config(
        ADMIN_USER_NAME=user_name,
        ADMIN_USER_PW=password,
        ADMIN_USER_EMAIL=f"{user_name}@example.com",
        AUTH_OIDC_PROVIDERS=[],
    )


def run_in_session(work):
    from medlogserver.db._session import get_async_session_context

    async def run():
        async with get_async_session_context() as session:
            return await work(session)

    return asyncio.run(run())


def start(config: Config):
    from medlogserver.db.access_grant import AccessGrantCRUD
    from medlogserver.db.user import UserCRUD

    return run_in_session(
        lambda session: ensure_bootstrap_admin(config, UserCRUD(session), AccessGrantCRUD(session))
    )


def stored(model, **column_values):
    async def query(session):
        statement = select(model)
        for column, value in column_values.items():
            statement = statement.where(getattr(model, column) == value)
        return list((await session.exec(statement)).all())

    return run_in_session(query)


def grants_of(user):
    from medlogserver.model.access_grant import AccessGrant

    return {
        (grant.role, grant.scope, grant.source, grant.expires_at)
        for grant in stored(AccessGrant, user_id=user.id)
    }


def events(action=None):
    from medlogserver.model.access_grant import AccessAuditEvent

    found = stored(AccessAuditEvent)
    return [event for event in found if action is None or event.action == action]


def password_is_valid(user, password: str) -> bool:
    from medlogserver.db.user_auth import UserAuthCRUD

    async def check(session):
        login = await UserAuthCRUD(session).get_basic_auth_source_by_user_id(user.id)
        return login is not None and login.verify_password(password)

    return run_in_session(check)


def test_bootstrap_admin_holds_a_config_admin_grant_after_every_start(isolated_db):
    from medlogserver.model.access_grant import AccessGrant

    admin = start(bootstrap_config())
    assert (admin.user_name, admin.deactivated) == ("admin", False)
    assert password_is_valid(admin, PASSWORD)
    assert grants_of(admin) == {("admin", "instance", "config", None)}
    assert [(event.action, event.actor_kind) for event in events()] == [
        ("user_created", "config"),
        ("grant_created", "config"),
    ]

    # A second start changes nothing.
    start(bootstrap_config())
    assert len(events()) == 2
    assert len(stored(AccessGrant, user_id=admin.id)) == 1

    # A grant removed behind MedLog's back comes back at the next start.
    async def delete_grants(session):
        for grant in (await session.exec(select(AccessGrant))).all():
            await session.delete(grant)
        await session.commit()

    run_in_session(delete_grants)
    start(bootstrap_config())
    assert grants_of(admin) == {("admin", "instance", "config", None)}
    assert len(events("grant_created")) == 2


def test_account_of_an_older_version_gets_the_grant_and_keeps_its_password(isolated_db):
    from medlogserver.db.user_auth import UserAuthCRUD
    from medlogserver.model.user import User
    from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuthCreate

    async def insert_old_account(session):
        user = User(user_name="admin")
        session.add(user)
        await session.commit()
        await session.refresh(user)
        await UserAuthCRUD(session).create(
            UserAuthCreate(
                user_id=user.id,
                auth_source_type=AllowedAuthSchemeType.basic,
                basic_password="password-set-by-the-operator",
            )
        )
        return user

    old_account = run_in_session(insert_old_account)
    admin = start(bootstrap_config(password="a-changed-admin-user-pw"))
    assert admin.id == old_account.id
    assert grants_of(admin) == {("admin", "instance", "config", None)}
    # ADMIN_USER_PW applies only when the account is created.
    assert password_is_valid(admin, "password-set-by-the-operator")
    assert events("user_created") == []


def test_changing_the_bootstrap_admin_name_moves_the_config_grant(sqlite_database):
    from medlogserver.model.access_grant import AccessGrant
    from medlogserver.model.user import User

    previous_admin = start(bootstrap_config("admin"))

    async def add_grants(session):
        carol = User(user_name="carol")
        session.add(carol)
        await session.commit()
        await session.refresh(carol)
        session.add(AccessGrant(user_id=carol.id, role="admin", scope="instance", source="config"))
        session.add(
            AccessGrant(
                user_id=previous_admin.id, role="viewer", scope="all_studies", source="manual"
            )
        )
        await session.commit()
        return carol

    carol = run_in_session(add_grants)
    root = start(bootstrap_config("root"))

    assert grants_of(root) == {("admin", "instance", "config", None)}
    assert grants_of(previous_admin) == {("viewer", "all_studies", "manual", None)}
    assert grants_of(carol) == set()
    assert password_is_valid(previous_admin, PASSWORD)
    revoked = events("grant_revoked")
    assert sorted(event.details["user_name"] for event in revoked) == ["admin", "carol"]
    assert {event.actor_kind for event in revoked} == {"config"}
    assert {event.details["admin_user_name"] for event in revoked} == {"root"}


def test_startup_does_not_reactivate_a_deactivated_bootstrap_admin(sqlite_database, caplog):
    from medlogserver.model.user import User

    admin = start(bootstrap_config())

    async def deactivate(session):
        user = await session.get(User, admin.id)
        user.deactivated = True
        session.add(user)
        await session.commit()

    run_in_session(deactivate)
    caplog.set_level(logging.WARNING)
    restarted = start(bootstrap_config())

    assert restarted.deactivated is True
    assert grants_of(admin) == {("admin", "instance", "config", None)}
    assert events("user_reactivated") == []
    [warning] = [
        record.getMessage() for record in caplog.records if "deactivated" in record.getMessage()
    ]
    assert "--reactivate" in warning
    # The Docker image has no `medlogserver` console script; only main.py runs there.
    assert "python ./main.py access grant" in warning


def test_reactivation_command_in_idp_mode_carries_an_end_of_the_grant():
    """The command line refuses a grant without `--expires` in idp mode, so the command the
    startup warning shows must work there as printed."""
    from medlogserver.access.bootstrap_admin import reactivation_command

    idp_config = Config(
        ADMIN_USER_NAME="admin",
        ADMIN_USER_PW=PASSWORD,
        ACCESS_MANAGEMENT_MODE="idp",
        ACCESS_BREAK_GLASS_MAX_DAYS=3,
        DISABLE_UI_PERMISSION_MANAGEMENT=None,
        AUTH_OIDC_TOKEN_STORAGE_SECRET="test-storage-secret",
        AUTH_OIDC_PROVIDERS=[
            {
                "PROVIDER_DISPLAY_NAME": "Bootstrap IdP",
                "CONFIGURATION_ENDPOINT": (
                    "https://idp.example.com/.well-known/openid-configuration"
                ),
                "CLIENT_ID": "medlog",
                "CLIENT_SECRET": "secret",
                "ROLE_MAPPING": {"group": ["admin"]},
            }
        ],
    )

    command = reactivation_command(idp_config, "admin")

    assert "--reactivate" in command
    assert "--expires" in command and "at most 3 days ahead" in command


def test_reactivation_command_outside_idp_mode_needs_no_end_of_the_grant():
    from medlogserver.access.bootstrap_admin import reactivation_command

    command = reactivation_command(
        Config(
            ADMIN_USER_NAME="admin",
            ADMIN_USER_PW=PASSWORD,
            ACCESS_MANAGEMENT_MODE="ui",
            DISABLE_UI_PERMISSION_MANAGEMENT=None,
            AUTH_OIDC_PROVIDERS=[],
        ),
        "admin",
    )

    assert command.endswith("--reactivate")
    assert "--expires" not in command
