"""The first OpenID Connect login into an existing local account takes that account over.

An OIDC login finds its account by user name. A local account with a password that never
logged in through OIDC and was not pre-registered for it may have been created by somebody else
under the name of a future OIDC user. Its first OIDC login removes the password, the managed API
tokens and the manual grants beyond single studies, then the group sync gives the rights of the
identity provider. A manual admin grant stays when the instance would have no administrator
without it.

In-process on a throwaway database: the real callback runs with a stand-in for the provider.
"""

import asyncio
import datetime

import pytest
from fastapi import Request
from sqlmodel import select

from access_instance import Instance, utc_now
from isolated_db import isolated_db  # noqa: F401
from medlogserver.api.auth import security
from medlogserver.api.auth.utils import OAuthContainer
from medlogserver.api.routes import routes_auth
from medlogserver.config import Config
from medlogserver.model.user_info_oidc import UserInfoOidc

pytestmark = pytest.mark.no_live_server

USER_NAME = "alice"
PASSWORD = "local-password-of-alice"


def build_provider() -> Config.OpenIDConnectProvider:
    config = Config(
        AUTH_OIDC_PROVIDERS=[
            {
                "PROVIDER_DISPLAY_NAME": "Takeover Test IdP",
                "CONFIGURATION_ENDPOINT": "https://idp.example.com/.well-known/openid-configuration",
                "CLIENT_ID": "client",
                "CLIENT_SECRET": "secret",
            }
        ],
        AUTH_OIDC_TOKEN_STORAGE_SECRET="takeover-test-secret",
    )
    return config.AUTH_OIDC_PROVIDERS[0]


class ProviderClientStandIn:
    """Hands out a token like the authlib client at the end of the provider's redirect."""

    async def authorize_access_token(self, request):
        return {"access_token": "stand-in-access-token", "token_type": "Bearer", "expires_in": 300}


def log_in_through_provider(monkeypatch, groups=None) -> str:
    """Run the OIDC callback for `USER_NAME` (token login). Returns the provider slug."""
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
    from medlogserver.db.study import StudyCRUD
    from medlogserver.db.user import UserCRUD
    from medlogserver.db.user_auth import UserAuthCRUD
    from medlogserver.db.user_session import UserSessionCRUD

    provider = build_provider()
    provider_slug = provider.get_provider_name_slug()
    monkeypatch.setitem(
        security.oauth_clients,
        provider_slug,
        OAuthContainer(client=ProviderClientStandIn(), config=provider),
    )

    async def userinfo_of_alice(token, oauth_client, force_userinfo_endpoint=False):
        return UserInfoOidc(
            provider_slug=provider_slug,
            sub=USER_NAME,
            email="alice@idp.example.com",
            groups=groups,
        )

    monkeypatch.setattr(routes_auth, "get_userinfo_from_token_or_endpoint", userinfo_of_alice)

    async def call_callback():
        async with get_async_session_context() as session:
            await routes_auth.auth_oidc_callback(
                request=Request(
                    {
                        "type": "http",
                        "session": {"login_type": "token"},
                        "client": ("127.0.0.1", 50000),
                        "headers": [],
                    }
                ),
                provider_slug=provider_slug,
                user_crud=UserCRUD(session),
                user_session_crud=UserSessionCRUD(session),
                user_auth_crud=UserAuthCRUD(session),
                study_crud=StudyCRUD(session),
                grant_crud=AccessGrantCRUD(session),
                audit_crud=AccessAuditEventCRUD(session),
            )

    asyncio.run(call_callback())
    return provider_slug


def set_account_fields(instance: Instance, **fields) -> None:
    from medlogserver.model.user import User

    async def update(session):
        user = await session.get(User, instance.users[USER_NAME].id)
        for name, value in fields.items():
            setattr(user, name, value)
        session.add(user)
        await session.commit()

    instance._run(instance._in_session(update))


def add_session_of_password_login(instance: Instance) -> None:
    from medlogserver.db.user_auth import UserAuthCRUD
    from medlogserver.model.user_session import UserSession

    async def insert(session):
        login = await UserAuthCRUD(session).get_basic_auth_source_by_user_id(
            instance.users[USER_NAME].id
        )
        session.add(
            UserSession(
                user_id=login.user_id,
                user_auth_id=login.id,
                session_name="browser of whoever knows the password",
                ip="127.0.0.1",
                user_agent="test",
            )
        )
        await session.commit()

    instance._run(instance._in_session(insert))


def count_sessions(instance: Instance) -> int:
    from medlogserver.model.user_session import UserSession

    async def query(session):
        return len((await session.exec(select(UserSession))).all())

    return instance._run(instance._in_session(query))


def grants_of_alice(instance: Instance) -> set:
    from medlogserver.model.access_grant import AccessGrant

    async def query(session):
        grants = (
            await session.exec(
                select(AccessGrant).where(AccessGrant.user_id == instance.users[USER_NAME].id)
            )
        ).all()
        return {(grant.role, grant.scope, grant.source) for grant in grants}

    return instance._run(instance._in_session(query))


def add_stored_oidc_login(instance: Instance, provider_slug: str) -> None:
    from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuth

    async def insert(session):
        session.add(
            UserAuth(
                user_id=instance.users[USER_NAME].id,
                auth_source_type=AllowedAuthSchemeType.oidc,
                oidc_provider_slug=provider_slug,
            )
        )
        await session.commit()

    instance._run(instance._in_session(insert))


def local_account_with_admin_and_study_grant(monkeypatch):
    instance = Instance(monkeypatch)
    # Another administrator, so removing the admin grant of alice does not leave the instance
    # without one (that case has its own test).
    instance.add_user("other_admin")
    instance.grant("other_admin", "admin")
    instance.add_user(USER_NAME)
    instance.add_password(USER_NAME, PASSWORD)
    instance.add_study()
    admin_grant_id = instance.grant(USER_NAME, "admin")
    study_grant_id = instance.grant(USER_NAME, "interviewer", scope="study")
    return instance, admin_grant_id, study_grant_id


def test_first_oidc_login_into_local_account_removes_password_and_manual_admin_grant(
    isolated_db, monkeypatch
):
    instance, admin_grant_id, study_grant_id = local_account_with_admin_and_study_grant(
        monkeypatch
    )
    add_session_of_password_login(instance)

    provider_slug = log_in_through_provider(monkeypatch, groups=[])

    assert not instance.password_is_valid(USER_NAME, PASSWORD)
    # The session belonged to the password login and goes with it.
    assert count_sessions(instance) == 1, "only the session of the OIDC login is left"
    assert grants_of_alice(instance) == {("interviewer", "study", "manual")}
    events = {event.action: event for event in instance.audit_events()}
    assert set(events) == {"password_removed", "grant_revoked"}
    password_event = events["password_removed"]
    assert password_event.actor_kind == "oidc_sync"
    assert password_event.target_user_id == instance.users[USER_NAME].id
    assert password_event.details["provider"] == provider_slug
    assert password_event.details["reason"] == "first_oidc_login_into_local_account"
    revocation_event = events["grant_revoked"]
    assert revocation_event.actor_kind == "oidc_sync"
    assert revocation_event.role == "admin"
    assert revocation_event.scope == "instance"
    assert revocation_event.source == "manual"
    assert revocation_event.details["grant_id"] == str(admin_grant_id)
    assert revocation_event.details["provider"] == provider_slug
    assert revocation_event.details["reason"] == "first_oidc_login_into_local_account"
    assert study_grant_id in instance.grant_ids()


def test_first_oidc_login_into_local_account_gives_the_roles_of_the_identity_provider(
    isolated_db, monkeypatch
):
    instance, _, _ = local_account_with_admin_and_study_grant(monkeypatch)
    instance.grant(USER_NAME, "exporter", scope="all_studies")
    admin_group = routes_auth.config.ADMIN_ROLE_NAME

    provider_slug = log_in_through_provider(monkeypatch, groups=[admin_group])

    assert grants_of_alice(instance) == {
        ("admin", "instance", f"oidc:{provider_slug}"),
        ("interviewer", "study", "manual"),
    }


def test_first_oidc_login_keeps_grants_beyond_single_studies_of_other_sources(
    isolated_db, monkeypatch
):
    instance = Instance(monkeypatch)
    instance.add_user(USER_NAME)
    instance.add_password(USER_NAME, PASSWORD)
    instance.grant(USER_NAME, "user_manager", source="provisioning")

    log_in_through_provider(monkeypatch, groups=[])

    assert not instance.password_is_valid(USER_NAME, PASSWORD)
    assert grants_of_alice(instance) == {("user_manager", "instance", "provisioning")}


def test_oidc_login_into_account_that_logged_in_through_oidc_before_removes_nothing(
    isolated_db, monkeypatch
):
    instance, _, _ = local_account_with_admin_and_study_grant(monkeypatch)
    set_account_fields(instance, last_oidc_login_at=utc_now() - datetime.timedelta(days=3))

    log_in_through_provider(monkeypatch, groups=[])

    assert instance.password_is_valid(USER_NAME, PASSWORD)
    assert grants_of_alice(instance) == {
        ("admin", "instance", "manual"),
        ("interviewer", "study", "manual"),
    }
    assert instance.audit_events() == []


def test_oidc_login_into_account_pre_registered_for_oidc_removes_nothing(
    isolated_db, monkeypatch
):
    instance, _, _ = local_account_with_admin_and_study_grant(monkeypatch)
    # An administrator may set a password on a pre-registered account on purpose.
    set_account_fields(instance, expected_auth_source="oidc")

    log_in_through_provider(monkeypatch, groups=[])

    assert instance.password_is_valid(USER_NAME, PASSWORD)
    assert grants_of_alice(instance) == {
        ("admin", "instance", "manual"),
        ("interviewer", "study", "manual"),
    }
    assert instance.audit_events() == []


def test_oidc_login_into_local_account_without_password_removes_nothing(
    isolated_db, monkeypatch
):
    instance = Instance(monkeypatch)
    instance.add_user(USER_NAME)
    instance.grant(USER_NAME, "admin")

    log_in_through_provider(monkeypatch, groups=[])

    assert grants_of_alice(instance) == {("admin", "instance", "manual")}
    assert instance.audit_events() == []


def test_first_oidc_login_into_local_account_revokes_its_managed_api_tokens(
    isolated_db, monkeypatch
):
    instance, _, _ = local_account_with_admin_and_study_grant(monkeypatch)
    token_id = instance.add_api_token(USER_NAME)

    provider_slug = log_in_through_provider(monkeypatch, groups=[])

    assert token_id not in instance.api_token_ids(USER_NAME)
    revocation_events = [
        event for event in instance.audit_events() if event.action == "token_revoked"
    ]
    assert len(revocation_events) == 1
    revocation_event = revocation_events[0]
    assert revocation_event.actor_kind == "oidc_sync"
    assert revocation_event.target_user_id == instance.users[USER_NAME].id
    assert revocation_event.details["token_id"] == str(token_id)
    assert revocation_event.details["name"] == "rules test"
    assert revocation_event.details["provider"] == provider_slug
    assert revocation_event.details["reason"] == "first_oidc_login_into_local_account"


def test_oidc_login_into_account_with_a_stored_oidc_login_removes_nothing(
    isolated_db, monkeypatch
):
    # An account that logged in through OIDC before `last_oidc_login_at` was recorded: only
    # its stored OIDC login shows it. A password on it was set by an administrator on purpose.
    instance, _, _ = local_account_with_admin_and_study_grant(monkeypatch)
    token_id = instance.add_api_token(USER_NAME)
    add_stored_oidc_login(instance, build_provider().get_provider_name_slug())

    log_in_through_provider(monkeypatch, groups=[])

    assert instance.password_is_valid(USER_NAME, PASSWORD)
    assert token_id in instance.api_token_ids(USER_NAME)
    assert grants_of_alice(instance) == {
        ("admin", "instance", "manual"),
        ("interviewer", "study", "manual"),
    }
    assert instance.audit_events() == []


def test_first_oidc_login_of_the_last_active_admin_keeps_the_admin_grant(
    isolated_db, monkeypatch
):
    instance = Instance(monkeypatch)
    # A deactivated administrator does not count as one.
    instance.add_user("deactivated_admin", deactivated=True)
    instance.grant("deactivated_admin", "admin")
    instance.add_user(USER_NAME)
    instance.add_password(USER_NAME, PASSWORD)
    admin_grant_id = instance.grant(USER_NAME, "admin")
    instance.grant(USER_NAME, "exporter", scope="all_studies")

    log_in_through_provider(monkeypatch, groups=[])

    assert not instance.password_is_valid(USER_NAME, PASSWORD)
    assert grants_of_alice(instance) == {("admin", "instance", "manual")}
    assert admin_grant_id in instance.grant_ids()
    revoked_roles = {
        event.role for event in instance.audit_events() if event.action == "grant_revoked"
    }
    assert revoked_roles == {"exporter"}
