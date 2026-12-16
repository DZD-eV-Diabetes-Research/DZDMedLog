"""Where a login reads the user's groups: the ID token first, the userinfo endpoint when the ID
token has no groups claim, the same order as the session renewal.

In-process, with the real login callback and a stand-in for the provider's client that answers
the code exchange and the userinfo call and counts the calls. The login against the real OIDC
mock is covered live in `tests_oidc_resync.py`.
"""

import asyncio
import datetime
from typing import List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from isolated_db import isolated_database
from medlogserver.api.auth import security
from medlogserver.api.auth.utils import OAuthContainer
from medlogserver.api.routes import routes_auth
from medlogserver.config import Config

pytestmark = pytest.mark.no_live_server

PROVIDER = Config.OpenIDConnectProvider(
    PROVIDER_DISPLAY_NAME="Login Groups IdP",
    CONFIGURATION_ENDPOINT="http://idp.invalid/.well-known/openid-configuration",
    CLIENT_ID="medlog",
    CLIENT_SECRET="secret",
    ROLE_MAPPING={"exporters": ["exporter"]},
)
PROVIDER_SLUG = PROVIDER.get_provider_name_slug()
PROVIDER_SOURCE = f"oidc:{PROVIDER_SLUG}"
LOGIN_SUB = "login-groups-user"


class ProviderClientStandIn:
    """Answers like an authlib client of the provider would, without a network."""

    def __init__(self, id_token_claims: dict, userinfo: Optional[dict] = None):
        self.id_token_claims = id_token_claims
        self.userinfo_answer = userinfo
        self.userinfo_calls: List[dict] = []

    async def authorize_access_token(self, request):
        expires_at = int(datetime.datetime.now(tz=datetime.UTC).timestamp()) + 300
        return {
            "access_token": "login-access-token",
            "token_type": "Bearer",
            "expires_at": expires_at,
            "userinfo": {"sub": LOGIN_SUB, "email": "login@example.com", "exp": expires_at}
            | self.id_token_claims,
        }

    async def userinfo(self, token):
        self.userinfo_calls.append(token)
        return dict(self.userinfo_answer or {})


@pytest.fixture
def login_app(request, tmp_path, monkeypatch):
    """One SQLite variant: where the groups come from does not depend on the database."""
    with isolated_database("sqlite_fk_on", request, tmp_path, monkeypatch):
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="login-groups-test")
        app.include_router(routes_auth.fast_api_auth_base_router, prefix="/api")
        yield TestClient(app)


def run_in_session(work):
    from medlogserver.db._session import get_async_session_context

    async def run():
        async with get_async_session_context() as session:
            return await work(session)

    return asyncio.run(run())


def add_user_with_provider_grant(role: Optional[str]):
    from medlogserver.model.access_grant import AccessGrant
    from medlogserver.model.user import User

    async def insert(session):
        user = User(user_name=PROVIDER.get_medlog_user_name(LOGIN_SUB))
        session.add(user)
        await session.commit()
        await session.refresh(user)
        if role is not None:
            session.add(
                AccessGrant(user_id=user.id, role=role, scope="all_studies", source=PROVIDER_SOURCE)
            )
            await session.commit()
        return user

    return run_in_session(insert)


def provider_roles_of(user) -> List[str]:
    from sqlmodel import select

    from medlogserver.model.access_grant import AccessGrant

    async def query(session):
        grants = await session.exec(
            select(AccessGrant).where(
                AccessGrant.user_id == user.id, AccessGrant.source == PROVIDER_SOURCE
            )
        )
        return sorted(grant.role for grant in grants.all())

    return run_in_session(query)


@pytest.mark.parametrize(
    "existing_role, stand_in_settings, expected_roles, is_userinfo_asked",
    [
        (
            None,
            dict(id_token_claims={}, userinfo={"sub": LOGIN_SUB, "groups": ["exporters"]}),
            ["exporter"],
            True,
        ),
        (
            "exporter",
            dict(id_token_claims={}, userinfo={"sub": LOGIN_SUB, "groups": []}),
            [],
            True,
        ),
        (
            None,
            dict(id_token_claims={"groups": ["exporters"]}, userinfo={"groups": []}),
            ["exporter"],
            False,
        ),
    ],
    ids=["userinfo-adds-group", "userinfo-removes-group", "id-token-has-groups"],
)
def test_login_reads_the_groups_from_the_userinfo_endpoint_when_the_id_token_has_none(
    login_app, monkeypatch, existing_role, stand_in_settings, expected_roles, is_userinfo_asked
):
    user = add_user_with_provider_grant(existing_role)
    stand_in = ProviderClientStandIn(**stand_in_settings)
    monkeypatch.setitem(
        security.oauth_clients, PROVIDER_SLUG, OAuthContainer(client=stand_in, config=PROVIDER)
    )

    response = login_app.get(f"/api/auth/oidc/callback/{PROVIDER_SLUG}")

    assert response.status_code == 200, response.text
    assert provider_roles_of(user) == expected_roles
    assert bool(stand_in.userinfo_calls) is is_userinfo_asked
    if is_userinfo_asked:
        assert stand_in.userinfo_calls[0]["access_token"] == "login-access-token"
