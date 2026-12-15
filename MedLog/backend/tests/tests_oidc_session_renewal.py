"""Renewing OIDC browser sessions: groups from the renewal answer, checks of that answer, the
maximum session age, and what ending a session removes.

In-process, with the real login check (`get_current_user_auth`) and a stand-in for the
provider's client: it answers the token renewal, the ID token check and the userinfo call as
each test needs, and counts the calls. The signature, issuer and audience checks of the ID token
belong to authlib; these tests only decide what happens with their result. The renewal against
the real OIDC mock is covered live in `tests_oidc_resync.py`.
"""

import asyncio
import datetime
import uuid
from typing import List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from isolated_db import isolated_database
from medlogserver.api.auth import security
from medlogserver.api.auth.utils import OAuthContainer
from medlogserver.api.routes import routes_access, routes_user
from medlogserver.config import Config

pytestmark = pytest.mark.no_live_server

PROVIDER = Config.OpenIDConnectProvider(
    PROVIDER_DISPLAY_NAME="Renewal IdP",
    CONFIGURATION_ENDPOINT="http://idp.invalid/.well-known/openid-configuration",
    CLIENT_ID="medlog",
    CLIENT_SECRET="secret",
    ROLE_MAPPING={"exporters": ["exporter"]},
)
PROVIDER_SLUG = PROVIDER.get_provider_name_slug()
PROVIDER_SOURCE = f"oidc:{PROVIDER_SLUG}"
LOGIN_SUB = "renewal-user-sub"


def now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.UTC).replace(tzinfo=None)


class ProviderClientStandIn:
    """Answers like an authlib client of the provider would, without a network."""

    def __init__(
        self,
        id_token_claims: Optional[dict] = None,
        id_token_error: Optional[Exception] = None,
        userinfo: Optional[dict] = None,
        userinfo_error: Optional[Exception] = None,
        refresh_error: Optional[Exception] = None,
    ):
        self.id_token_claims = id_token_claims
        self.id_token_error = id_token_error
        self.userinfo_answer = userinfo
        self.userinfo_error = userinfo_error
        self.refresh_error = refresh_error
        self.refresh_calls = 0
        self.refresh_parameters: List[dict] = []
        self.userinfo_calls: List[dict] = []

    async def fetch_access_token(self, **parameters):
        self.refresh_calls += 1
        self.refresh_parameters.append(parameters)
        if self.refresh_error is not None:
            raise self.refresh_error
        answer = {
            "access_token": f"new-access-token-{self.refresh_calls}",
            "token_type": "Bearer",
            "expires_at": int(now().replace(tzinfo=datetime.UTC).timestamp()) + 300,
        }
        if self.id_token_claims is not None or self.id_token_error is not None:
            answer["id_token"] = "header.payload.signature"
        return answer

    async def parse_id_token(self, token, nonce):
        if self.id_token_error is not None:
            raise self.id_token_error
        return dict(self.id_token_claims)

    async def userinfo(self, token):
        self.userinfo_calls.append(token)
        if self.userinfo_error is not None:
            raise self.userinfo_error
        return dict(self.userinfo_answer or {})


@pytest.fixture
def renewal_database(request, tmp_path, monkeypatch):
    """One SQLite variant: the rules here do not depend on the database."""
    with isolated_database("sqlite_fk_on", request, tmp_path, monkeypatch) as database:
        yield database


@pytest.fixture
def renewal_app(renewal_database, monkeypatch):
    monkeypatch.setattr(security.config, "AUTH_OIDC_MAX_SESSION_AGE_HOURS", None)
    app = FastAPI()
    app.include_router(routes_user.fast_api_user_self_service_router, prefix="/api")
    app.include_router(routes_access.fast_api_access_router, prefix="/api")
    return TestClient(app)


def use_provider_client(monkeypatch, stand_in: ProviderClientStandIn, provider=PROVIDER):
    monkeypatch.setitem(
        security.oauth_clients, PROVIDER_SLUG, OAuthContainer(client=stand_in, config=provider)
    )


def run_in_session(work):
    from medlogserver.db._session import get_async_session_context

    async def run():
        async with get_async_session_context() as session:
            return await work(session)

    return asyncio.run(run())


def add_user(name: str):
    from medlogserver.model.user import User

    async def insert(session):
        user = User(user_name=name)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user

    return run_in_session(insert)


def add_oidc_login(user, *, hours_ago: float = 0, is_expired: bool = True, login_groups=None):
    """An OIDC login record with its browser session. The stored token is what the login
    left behind: its userinfo still lists `login_groups`. Returns (login record id, session id)."""
    from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuth
    from medlogserver.model.user_session import UserSession

    created_at = now() - datetime.timedelta(hours=hours_ago)
    epoch_now = int(now().replace(tzinfo=datetime.UTC).timestamp())
    expires_at = 1 if is_expired else epoch_now + 3600

    async def insert(session):
        login_record = UserAuth(
            user_id=user.id,
            auth_source_type=AllowedAuthSchemeType.oidc,
            oidc_provider_slug=PROVIDER_SLUG,
            created_at=created_at,
        )
        login_record.set_oidc_token(
            {
                "access_token": "login-access-token",
                "refresh_token": "login-refresh-token",
                "expires_at": expires_at,
                "userinfo": {
                    "sub": LOGIN_SUB,
                    "iss": "http://idp.invalid",
                    "groups": login_groups or [],
                },
            }
        )
        login_record.expires_at_epoch_time = expires_at
        session.add(login_record)
        await session.commit()
        browser_session = UserSession(
            user_id=user.id, user_auth_id=login_record.id, expires_at_epoch_time=expires_at
        )
        session.add(browser_session)
        await session.commit()
        return login_record.id, browser_session.id

    return run_in_session(insert)


def add_login_token(user, source_login_record_id: uuid.UUID) -> str:
    """A login token derived from an OIDC login (not a managed token)."""
    from medlogserver.db.user_auth import UserAuthCRUD
    from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuthCreate

    async def insert(session):
        token = UserAuthCreate(
            user_id=user.id,
            auth_source_type=AllowedAuthSchemeType.api_token,
            api_token_source_user_auth_id=source_login_record_id,
        )
        token.generate_api_token()
        await UserAuthCRUD(session).create(token)
        return token.get_api_token()

    return run_in_session(insert)


def add_provider_grant(user, role="exporter"):
    from medlogserver.model.access_grant import AccessGrant

    async def insert(session):
        session.add(
            AccessGrant(user_id=user.id, role=role, scope="all_studies", source=PROVIDER_SOURCE)
        )
        await session.commit()

    run_in_session(insert)


def stored_rows(user):
    """(grants, oidc_sync events, login records, browser sessions) of the user."""
    from sqlmodel import select

    from medlogserver.model.access_grant import AccessAuditEvent, AccessGrant
    from medlogserver.model.user_auth import UserAuth
    from medlogserver.model.user_session import UserSession

    async def query(session):
        grants = (
            await session.exec(select(AccessGrant).where(AccessGrant.user_id == user.id))
        ).all()
        events = (
            await session.exec(
                select(AccessAuditEvent).where(
                    AccessAuditEvent.target_user_id == user.id,
                    AccessAuditEvent.action == "oidc_sync",
                )
            )
        ).all()
        logins = (await session.exec(select(UserAuth).where(UserAuth.user_id == user.id))).all()
        sessions = (
            await session.exec(select(UserSession).where(UserSession.user_id == user.id))
        ).all()
        return list(grants), list(events), list(logins), list(sessions)

    return run_in_session(query)


def request_access(client: TestClient, session_id: uuid.UUID):
    client.cookies.set(security.SESSION_COOKIE_NAME, str(session_id))
    try:
        return client.get("/api/user/me/access")
    finally:
        client.cookies.clear()


def all_studies_roles(response) -> set:
    return {(role["role"], role["source"]) for role in response.json()["all_studies"]["roles"]}


# ── groups after a renewal ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "stand_in_settings, is_userinfo_asked",
    [
        (dict(id_token_claims={"sub": LOGIN_SUB, "groups": []}), False),
        (dict(userinfo={"sub": LOGIN_SUB, "groups": []}), True),
        (dict(id_token_claims={"sub": LOGIN_SUB}, userinfo={"groups": []}), True),
        (dict(id_token_claims={"sub": LOGIN_SUB, "userinfo": {"groups": []}}), False),
    ],
    ids=["id-token", "userinfo", "id-token-without-groups", "nested-in-id-token"],
)
def test_groups_are_read_from_the_renewal_and_never_from_the_stored_login(
    renewal_app, monkeypatch, stand_in_settings, is_userinfo_asked
):
    user = add_user("renewal-groups")
    add_provider_grant(user)
    _, session_id = add_oidc_login(user, login_groups=["exporters"])
    stand_in = ProviderClientStandIn(**stand_in_settings)
    use_provider_client(monkeypatch, stand_in)

    response = request_access(renewal_app, session_id)

    # The request that renewed the session already sees the rights of the new groups.
    assert response.status_code == 200, response.text
    assert all_studies_roles(response) == set()
    grants, [event], [login_record], _ = stored_rows(user)
    assert grants == []
    assert event.details["trigger"] == "token_refresh"
    assert bool(stand_in.userinfo_calls) is is_userinfo_asked
    # The renewal keeps the scopes of the login: asking for the configured scopes again is
    # refused by providers that granted fewer of them.
    assert [parameters.get("scope", "unset") for parameters in stand_in.refresh_parameters] == [
        None
    ]
    if is_userinfo_asked:
        assert stand_in.userinfo_calls[0]["access_token"] == "new-access-token-1"
    # The stored token keeps only what identifies the login, no outdated groups.
    assert login_record.get_decrypted_oidc_token()["userinfo"] == {
        "sub": LOGIN_SUB,
        "iss": "http://idp.invalid",
    }


@pytest.mark.parametrize(
    "stand_in_settings",
    [
        dict(userinfo={"sub": LOGIN_SUB}),
        dict(userinfo_error=RuntimeError("userinfo endpoint answered 500")),
        dict(id_token_claims={"sub": LOGIN_SUB, "groups": "exporters"}, userinfo={}),
    ],
    ids=["no-groups-claim", "userinfo-fails", "groups-not-a-list"],
)
def test_renewal_without_usable_groups_keeps_rights_and_session(
    renewal_app, monkeypatch, stand_in_settings
):
    user = add_user("renewal-no-groups")
    add_provider_grant(user)
    _, session_id = add_oidc_login(user, login_groups=["exporters"])
    use_provider_client(monkeypatch, ProviderClientStandIn(**stand_in_settings))

    response = request_access(renewal_app, session_id)

    assert response.status_code == 200, response.text
    assert all_studies_roles(response) == {("exporter", PROVIDER_SOURCE)}
    grants, events, _, sessions = stored_rows(user)
    assert [(grant.role, grant.source) for grant in grants] == [("exporter", PROVIDER_SOURCE)]
    assert events == []
    assert len(sessions) == 1


def test_switching_off_resync_keeps_the_rights_of_the_login(renewal_app, monkeypatch):
    user = add_user("renewal-switched-off")
    add_provider_grant(user)
    _, session_id = add_oidc_login(user, login_groups=["exporters"])
    stand_in = ProviderClientStandIn(id_token_claims={"sub": LOGIN_SUB, "groups": []})
    provider = PROVIDER.model_copy(update={"RESYNC_GROUPS_ON_REFRESH": False})
    use_provider_client(monkeypatch, stand_in, provider)

    response = request_access(renewal_app, session_id)

    assert response.status_code == 200, response.text
    assert stand_in.refresh_calls == 1
    assert all_studies_roles(response) == {("exporter", PROVIDER_SOURCE)}
    assert stored_rows(user)[1] == []


# ── a renewal answer that does not belong to the login ───────────────────────


@pytest.mark.parametrize(
    "stand_in_settings",
    [
        dict(id_token_claims={"sub": "someone-else", "groups": []}),
        dict(id_token_error=ValueError("bad signature")),
        dict(refresh_error=RuntimeError("refresh token rejected")),
    ],
    ids=["other-subject", "id-token-fails-the-check", "renewal-fails"],
)
def test_renewal_answer_that_does_not_belong_to_the_login_ends_the_session(
    renewal_app, monkeypatch, stand_in_settings
):
    user = add_user("renewal-foreign-answer")
    add_provider_grant(user)
    _, session_id = add_oidc_login(user, login_groups=["exporters"])
    use_provider_client(monkeypatch, ProviderClientStandIn(**stand_in_settings))

    assert request_access(renewal_app, session_id).status_code == 401
    assert request_access(renewal_app, session_id).status_code == 401
    grants, events, logins, sessions = stored_rows(user)
    assert (logins, sessions, events) == ([], [], [])
    assert [grant.role for grant in grants] == ["exporter"]


def test_login_stays_checkable_over_several_renewals(renewal_app, monkeypatch):
    user = add_user("renewal-twice")
    login_record_id, session_id = add_oidc_login(user)
    stand_in = ProviderClientStandIn(id_token_claims={"sub": LOGIN_SUB, "groups": ["exporters"]})
    use_provider_client(monkeypatch, stand_in)

    assert request_access(renewal_app, session_id).status_code == 200
    run_in_session(lambda session: _expire_login_record(session, login_record_id))
    response = request_access(renewal_app, session_id)

    assert response.status_code == 200, response.text
    assert stand_in.refresh_calls == 2
    assert all_studies_roles(response) == {("exporter", PROVIDER_SOURCE)}


async def _expire_login_record(session, login_record_id):
    from medlogserver.model.user_auth import UserAuth

    login_record = await session.get(UserAuth, login_record_id)
    login_record.expires_at_epoch_time = 1
    session.add(login_record)
    await session.commit()


# ── maximum session age ───────────────────────────────────────────────────────


@pytest.mark.parametrize("way_in", ["browser-session", "login-token"])
@pytest.mark.parametrize(
    "max_age_hours, hours_ago, is_accepted",
    [(8, 7, True), (8, 9, False), (8, 24 * 30, False), (None, 24 * 30, True)],
)
def test_oidc_logins_older_than_the_maximum_session_age_must_log_in_again(
    renewal_app, monkeypatch, way_in, max_age_hours, hours_ago, is_accepted
):
    monkeypatch.setattr(security.config, "AUTH_OIDC_MAX_SESSION_AGE_HOURS", max_age_hours)
    stand_in = ProviderClientStandIn()
    use_provider_client(monkeypatch, stand_in)
    user = add_user("session-age")
    # Another device of the same user logged in just now: that never saves an old login.
    add_oidc_login(user, is_expired=False)
    login_record_id, session_id = add_oidc_login(user, hours_ago=hours_ago, is_expired=False)

    def request():
        if way_in == "browser-session":
            return request_access(renewal_app, session_id)
        return renewal_app.get(
            "/api/user/me/access", headers={"Authorization": f"Bearer {login_token}"}
        )

    login_token = add_login_token(user, login_record_id)
    assert request().status_code == (200 if is_accepted else 401)
    assert request().status_code == (200 if is_accepted else 401)
    assert stand_in.refresh_calls == 0
    remaining_login_ids = {login.id for login in stored_rows(user)[2]}
    assert (login_record_id in remaining_login_ids) is is_accepted


def test_maximum_session_age_counts_from_the_login_not_from_the_last_renewal(
    renewal_app, monkeypatch
):
    monkeypatch.setattr(security.config, "AUTH_OIDC_MAX_SESSION_AGE_HOURS", 8)
    use_provider_client(
        monkeypatch, ProviderClientStandIn(id_token_claims={"sub": LOGIN_SUB, "groups": []})
    )
    user = add_user("session-age-renewed")
    login_record_id, session_id = add_oidc_login(user, hours_ago=7)
    assert request_access(renewal_app, session_id).status_code == 200

    async def make_login_older(session):
        from medlogserver.model.user_auth import UserAuth

        login_record = await session.get(UserAuth, login_record_id)
        assert login_record.created_at < now() - datetime.timedelta(hours=6)
        login_record.created_at = now() - datetime.timedelta(hours=9)
        session.add(login_record)
        await session.commit()

    run_in_session(make_login_older)
    assert request_access(renewal_app, session_id).status_code == 401


def test_maximum_session_age_leaves_password_logins_and_managed_tokens_alone(
    renewal_app, monkeypatch
):
    from medlogserver.db.user_auth import UserAuthCRUD
    from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuthCreate
    from medlogserver.model.user_session import UserSession

    monkeypatch.setattr(security.config, "AUTH_OIDC_MAX_SESSION_AGE_HOURS", 1)
    monkeypatch.setattr(security.config, "API_TOKEN_MANAGEMENT_ENABLED", True)
    user = add_user("session-age-password")

    async def insert(session):
        password = await UserAuthCRUD(session).create(
            UserAuthCreate(
                user_id=user.id,
                auth_source_type=AllowedAuthSchemeType.basic,
                basic_password="a-long-password-4711",
            )
        )
        password.created_at = now() - datetime.timedelta(days=730)
        session.add(password)
        browser_session = UserSession(user_id=user.id, user_auth_id=password.id)
        session.add(browser_session)
        managed_token = UserAuthCreate(
            user_id=user.id, auth_source_type=AllowedAuthSchemeType.api_token
        )
        managed_token.generate_api_token()
        stored_token = await UserAuthCRUD(session).create(managed_token)
        stored_token.created_at = now() - datetime.timedelta(days=30)
        session.add(stored_token)
        await session.commit()
        return browser_session.id, managed_token.get_api_token()

    session_id, managed_token = run_in_session(insert)

    assert request_access(renewal_app, session_id).status_code == 200
    response = renewal_app.get(
        "/api/user/me/access", headers={"Authorization": f"Bearer {managed_token}"}
    )
    assert response.status_code == 200, response.text


# ── what ending a session removes ─────────────────────────────────────────────


def test_ending_a_session_never_removes_the_password(renewal_app):
    from medlogserver.db.user_auth import UserAuthCRUD
    from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuthCreate
    from medlogserver.model.user_session import UserSession

    user = add_user("session-end-password")

    async def insert(session):
        password = await UserAuthCRUD(session).create(
            UserAuthCreate(
                user_id=user.id,
                auth_source_type=AllowedAuthSchemeType.basic,
                basic_password="a-long-password-4711",
            )
        )
        browser_session = UserSession(
            user_id=user.id, user_auth_id=password.id, expires_at_epoch_time=1
        )
        session.add(browser_session)
        await session.commit()
        return browser_session.id

    session_id = run_in_session(insert)

    assert request_access(renewal_app, session_id).status_code == 401
    _, _, logins, sessions = stored_rows(user)
    assert sessions == []
    assert [login.auth_source_type for login in logins] == ["basic"]


def test_session_renewal_settings_default_to_resync_on_and_no_maximum_age():
    from pydantic import ValidationError

    assert PROVIDER.RESYNC_GROUPS_ON_REFRESH is True
    assert Config(AUTH_OIDC_PROVIDERS=[]).AUTH_OIDC_MAX_SESSION_AGE_HOURS is None
    configured = Config(AUTH_OIDC_PROVIDERS=[], AUTH_OIDC_MAX_SESSION_AGE_HOURS=12)
    assert configured.AUTH_OIDC_MAX_SESSION_AGE_HOURS == 12
    for invalid in (0, -1):
        with pytest.raises(ValidationError, match="AUTH_OIDC_MAX_SESSION_AGE_HOURS"):
            Config(AUTH_OIDC_PROVIDERS=[], AUTH_OIDC_MAX_SESSION_AGE_HOURS=invalid)
