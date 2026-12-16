"""The MedLog user name of an OpenID Connect account, by which every login finds its account.

In-process: `Config` objects are built directly, no live server involved.
"""

import pytest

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
