"""The MedLog user name of an OpenID Connect account, by which every login finds its account.

In-process: `Config` objects are built directly, no live server involved.
"""

import asyncio

import pytest
from fastapi import Request

from medlogserver.access.errors import AccessDenied
from medlogserver.api.auth import security
from medlogserver.api.auth.utils import OAuthContainer
from medlogserver.api.routes import routes_auth
from medlogserver.config import Config
from medlogserver.model.user import UserCreate
from medlogserver.model.user_info_oidc import UserInfoOidc

pytestmark = pytest.mark.no_live_server


def build_provider(prefix_user_name: bool) -> Config.OpenIDConnectProvider:
    config = Config(
        AUTH_OIDC_PROVIDERS=[
            {
                "PROVIDER_DISPLAY_NAME": "Name Test IdP",
                "CONFIGURATION_ENDPOINT": "https://idp.example.com/.well-known/openid-configuration",
                "CLIENT_ID": "client",
                "CLIENT_SECRET": "secret",
                "PREFIX_USERNAME_WITH_PROVIDER_SLUG": prefix_user_name,
            }
        ],
        AUTH_OIDC_TOKEN_STORAGE_SECRET="user-name-test-secret",
    )
    return config.AUTH_OIDC_PROVIDERS[0]


@pytest.mark.parametrize(
    "prefix_user_name, expected_user_name",
    [(False, "john.doe"), (True, "name-test-idp_john.doe")],
)
def test_account_created_at_the_first_login_is_found_again_by_later_logins(
    prefix_user_name, expected_user_name
):
    provider = build_provider(prefix_user_name)
    userinfo = UserInfoOidc(
        provider_slug=provider.get_provider_name_slug(), sub="john.doe", email="john@example.com"
    )
    created = UserCreate.from_oidc_userinfo(userinfo, provider)
    # The login looks the account up by `get_medlog_user_name`; it has to be the created name.
    assert created.user_name == expected_user_name
    assert provider.get_medlog_user_name(userinfo.preferred_username) == expected_user_name
    assert created.expected_auth_source == "oidc"


class ProviderClientStandIn:
    """Hands out a token like the authlib client at the end of the provider's redirect."""

    async def authorize_access_token(self, request):
        return {"access_token": "stand-in-access-token", "token_type": "Bearer"}


def test_oidc_login_with_the_name_of_the_configured_admin_is_refused(monkeypatch):
    provider = build_provider(prefix_user_name=False)
    provider_slug = provider.get_provider_name_slug()
    admin_user_name = routes_auth.config.ADMIN_USER_NAME
    monkeypatch.setitem(
        security.oauth_clients,
        provider_slug,
        OAuthContainer(client=ProviderClientStandIn(), config=provider),
    )

    async def userinfo_with_the_admin_name(token, oauth_client, force_userinfo_endpoint=False):
        return UserInfoOidc(
            provider_slug=provider_slug, sub=admin_user_name, email="admin@idp.example.com"
        )

    monkeypatch.setattr(
        routes_auth, "get_userinfo_from_token_or_endpoint", userinfo_with_the_admin_name
    )
    # The refusal comes before any account lookup, so no CRUD is needed.
    with pytest.raises(AccessDenied) as raised:
        asyncio.run(
            routes_auth.auth_oidc_callback(
                request=Request({"type": "http", "session": {"login_type": "session"}}),
                provider_slug=provider_slug,
                user_crud=None,
                user_session_crud=None,
                user_auth_crud=None,
                study_crud=None,
                grant_crud=None,
                audit_crud=None,
            )
        )
    assert raised.value.status_code == 403
    assert raised.value.reason == "managed_by_config"
    assert "reserviert" in raised.value.detail
