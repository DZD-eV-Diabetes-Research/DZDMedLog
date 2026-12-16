from typing import Any, Dict, List, Optional
from authlib.integrations.starlette_client.apps import StarletteOAuth2App
import httpx

from fastapi import Request
import uuid
import datetime

import base64
import os
import hashlib
import json
from dataclasses import dataclass
from authlib.oauth2.rfc6749 import OAuth2Token
from authlib.integrations.starlette_client import OAuth
from authlib.integrations.starlette_client.apps import StarletteOAuth2App
from authlib.integrations.starlette_client.integration import StarletteIntegration
from medlogserver.model.user_info_oidc import UserInfoOidc, groups_from_claim
from medlogserver.utils import get_value_from_first_dict_with_key
from medlogserver.model.user_auth import (
    UserAuth,
    UserAuthCreate,
    AllowedAuthSchemeType,
    OidcTokenDecryptionError,
)
from medlogserver.db.user_auth import (
    UserAuthCRUD,
    UserAuth,
    AllowedAuthSchemeType,
    UserAuthUpdate,
)


from medlogserver.db.user_session import UserSessionCRUD, UserSession
from medlogserver.model.user import User
from medlogserver.config import Config
from medlogserver.log import get_logger


def generate_client_session_id(request: Request) -> str:
    ip = request.client.host
    user_agent = request.headers.get("user-agent", "unknown")
    timestamp = datetime.datetime.now(tz=datetime.UTC).isoformat()
    salt = str(uuid.uuid4())

    raw_string = f"{timestamp}-{ip}-{user_agent}-{salt}"
    session_id = hashlib.sha256(raw_string.encode()).hexdigest()

    return session_id


log = get_logger()
config = Config()


@dataclass
class OAuthContainer:
    client: StarletteOAuth2App
    config: Config.OpenIDConnectProvider


def register_and_create_oauth_clients():
    oauth_clients_: dict[str, OAuthContainer] = {}
    for oauth_config in config.AUTH_OIDC_PROVIDERS:
        oauth = OAuth()
        provider_slug_ = oauth_config.get_provider_name_slug()
        oauth.register(
            name=oauth_config.get_provider_name_slug(),
            client_id=oauth_config.CLIENT_ID,
            client_secret=oauth_config.CLIENT_SECRET.get_secret_value(),
            server_metadata_url=oauth_config.CONFIGURATION_ENDPOINT,
            client_kwargs={
                "scope": oauth_config.get_scopes_as_string(),
            },
        )
        oa_client: StarletteOAuth2App = oauth.create_client(
            oauth_config.get_provider_name_slug()
        )
        oauth_clients_[provider_slug_] = OAuthContainer(
            client=oa_client, config=oauth_config
        )
    return oauth_clients_


@dataclass
class OidcRefreshResult:
    user_auth: UserAuth
    # The token response of the provider, before it was merged into the stored token.
    response: dict
    # The checked claims of the response's ID token. None when the response has none.
    id_token_claims: Optional[dict]


def _login_identity(stored_token: dict) -> dict:
    """`sub` and `iss` of the login this stored token belongs to."""
    userinfo = stored_token.get("userinfo")
    if not isinstance(userinfo, dict):
        return {}
    return {key: userinfo[key] for key in ("sub", "iss") if key in userinfo}


async def _checked_id_token_claims(
    oauth_client: OAuthContainer, response: dict, login_identity: dict
) -> Optional[dict]:
    """The claims of the ID token in a refresh response, after checking signature, issuer,
    audience and expiry (authlib) and that it names the same subject as the login."""
    if "id_token" not in response:
        return None
    # A refresh response carries no nonce, the login's nonce was checked at login.
    claims = await oauth_client.client.parse_id_token(response, nonce=None)
    if "sub" in login_identity and claims.get("sub") != login_identity["sub"]:
        raise ValueError("the ID token names another subject than the login")
    return dict(claims)


async def oidc_refresh_access_token(
    oauth_client: OAuthContainer,
    user_auth_crud: UserAuthCRUD,
    user_auth: UserAuth,
    user_session_crud: UserSessionCRUD,
    user_session: UserSession,
    raise_custom_expection_if_fails: Exception = None,
) -> OidcRefreshResult:
    log.debug("REFRESH OIDC TOKEN")
    # sanity check
    assert user_session.user_auth_id == user_auth.id
    provider_slug = oauth_client.config.get_provider_name_slug()
    try:
        old_token = user_auth.get_decrypted_oidc_token()
    except OidcTokenDecryptionError as error:
        # The stored token is unrecoverable (storage secret changed). Treat this as
        # "not authenticated" instead of a server error, so the client can log in again.
        log.warning(f"OIDC token refresh failed: {error}")
        if raise_custom_expection_if_fails:
            raise raise_custom_expection_if_fails
        raise
    refresh_token = old_token.get("refresh_token")
    if not refresh_token:
        log.warning("OIDC token refresh failed: no refresh_token stored for this session")
        if raise_custom_expection_if_fails:
            raise raise_custom_expection_if_fails
        raise ValueError("No refresh_token available")
    login_identity = _login_identity(old_token)
    try:
        # fetch_access_token loads the token_endpoint from server metadata internally.
        # Do NOT pass token_endpoint as a positional arg, the first param is redirect_uri.
        # scope=None keeps authlib from sending the configured scopes again: a provider that
        # granted fewer scopes at login (e.g. no `groups` scope) refuses a refresh asking for
        # more. Without a scope the refresh keeps the scopes of the login (RFC 6749, 6).
        new_access_token = await oauth_client.client.fetch_access_token(
            grant_type="refresh_token",
            refresh_token=refresh_token,
            scope=None,
        )
    except Exception as error:
        log.error(
            f"OIDC token refresh failed for provider '{provider_slug}': {error}", exc_info=True
        )
        if raise_custom_expection_if_fails:
            raise raise_custom_expection_if_fails
        raise
    try:
        id_token_claims = await _checked_id_token_claims(
            oauth_client, new_access_token, login_identity
        )
    except Exception as error:
        # An ID token that does not check out is no proof of the login: end the session
        # like a failed refresh.
        log.warning(
            f"OIDC token refresh for provider '{provider_slug}' returned an ID token that "
            f"failed the check ({type(error).__name__}: {error}). The session ends."
        )
        if raise_custom_expection_if_fails:
            raise raise_custom_expection_if_fails
        raise error
    # The stored userinfo of the login (groups, name, mail) is outdated after a refresh and
    # must never be read as current. Keep only what identifies the login.
    user_auth.update_oidc_token(dict(new_access_token) | {"userinfo": login_identity})
    user_session.expires_at_epoch_time = new_access_token.get("expires_at")
    user_session = await user_session_crud.update(user_session)
    user_auth_update = UserAuthUpdate(
        oidc_token=user_auth.get_decrypted_oidc_token(),
        expires_at_epoch_time=new_access_token.get("expires_at"),
    )
    user_auth = await user_auth_crud.update(user_auth_update, user_auth.id)
    return OidcRefreshResult(
        user_auth=user_auth, response=dict(new_access_token), id_token_claims=id_token_claims
    )


def _groups_in_claims(claims: dict, oidc_config: Config.OpenIDConnectProvider):
    """The groups claim from token or userinfo claims; some providers nest custom claims in
    an inner `userinfo` object."""
    claim_name = oidc_config.USER_GROUPS_CLAIM
    nested = claims.get("userinfo")
    sources = [claims, nested] if isinstance(nested, dict) else [claims]
    return groups_from_claim(
        get_value_from_first_dict_with_key(sources, claim_name, None),
        claim_name=claim_name,
        provider_slug=oidc_config.get_provider_name_slug(),
    )


async def read_groups_from_userinfo_endpoint(
    oauth_client: OAuthContainer, token: dict, occasion: str
) -> Optional[List[str]]:
    """The groups the userinfo endpoint reports for the access token in `token`. None when
    the endpoint fails or sends no usable groups claim. `occasion` (e.g. "at login") only
    goes into the log."""
    try:
        userinfo = await oauth_client.client.userinfo(token=token)
    except Exception as error:
        log.warning(
            f"OIDC provider '{oauth_client.config.get_provider_name_slug()}': the userinfo "
            f"endpoint failed {occasion} ({type(error).__name__}). Rights from this provider "
            f"stay as they are."
        )
        return None
    return _groups_in_claims(dict(userinfo), oauth_client.config)


async def read_groups_after_refresh(
    oauth_client: OAuthContainer, refresh: OidcRefreshResult
) -> Optional[List[str]]:
    """The user's groups as the provider reports them now: from the ID token of the refresh,
    else from the userinfo endpoint with the new access token. Never from the stored login.
    None when neither has a usable groups claim, or the userinfo endpoint fails."""
    if refresh.id_token_claims is not None:
        groups = _groups_in_claims(refresh.id_token_claims, oauth_client.config)
        if groups is not None:
            return groups
    return await read_groups_from_userinfo_endpoint(
        oauth_client, refresh.response, "after a token refresh"
    )


async def _get_api_token_user_auth(
    user_auth_crud: UserAuthCRUD, token: str
) -> UserAuth:
    try:
        token_identifier, token_payload = token.split(".", maxsplit=1)
    except ValueError:
        return None
    token: UserAuth = await user_auth_crud.get_api_token_by_id(
        token_id=token_identifier
    )
    return token


async def validate_api_token(
    token: str,
    not_authenticated_exception: Exception,
    user_auth_crud: Optional[UserAuthCRUD] = None,
    user_auth: Optional[UserAuth] = None,
) -> UserAuth:
    if user_auth_crud is None and user_auth is None:
        raise ValueError(
            "Expected either user_auth_crud or user_auth have to be provided. Both None."
        )
    token_user_auth = user_auth
    if token_user_auth is None:
        token_user_auth: UserAuth = await _get_api_token_user_auth(
            user_auth_crud=user_auth_crud, token=token
        )
    if token_user_auth is None:
        log.debug("Token not existent")
        raise not_authenticated_exception
    if token_user_auth.is_expired():
        log.debug("Token expired")
        raise not_authenticated_exception
    token_user_auth.verify_api_token(
        token,
        raise_exception_if_wrong=not_authenticated_exception,
    )
    if user_auth_crud is not None:
        await user_auth_crud.record_api_token_use(token_user_auth, token)
    return token_user_auth


async def wipe_expired_user_session_or_user_auth(
    user_auth: UserAuth,
    user_auth_crud: UserAuthCRUD,
    user_session: Optional[UserSession] = None,
    user_session_crud: Optional[UserSessionCRUD] = None,
):
    """End a session that may not go on: its session row goes, and an OIDC login record
    with it (it belongs to this one session). A password record is never deleted."""
    if user_session is not None and user_session_crud is not None:
        await user_session_crud.delete(user_session.id)
    if user_auth is not None and user_auth.auth_source_type == AllowedAuthSchemeType.oidc:
        if user_session_crud is not None:
            await user_session_crud.delete_all_of_user_auth(user_auth.id)
        await user_auth_crud.delete(user_auth.id)


def get_access_token_expires_at_value_from_token(token: dict) -> int:
    raw_userinfo: Dict | None = None
    if "userinfo" in token and "exp" in token["userinfo"]:
        return token["userinfo"]["exp"]
    if "expire_at" in token:
        return token["expires_at"]
    if "expires_in" in token and "userinfo" in token and "iat" in token["userinfo"]:
        return token["userinfo"]["iat"] - token["expires_in"]
    if "expires_in" in token:
        # this should never happen. not sure if we should do this anyway...
        # Todo: review this
        log.warning("ARE WE SURE THAT WE WANT TO CALCULATE THE expire time like this?")
        return int(datetime.datetime.now().timestamp()) - token["expires_in"]
    raise ValueError("Can not determine expires_at time for oidc token.")


async def get_userinfo_from_token_or_endpoint(
    token: dict,
    oauth_client: OAuthContainer,
    force_userinfo_endpoint: bool = False,
) -> UserInfoOidc:
    raw_userinfo: Dict | None = None
    is_read_from_id_token = "userinfo" in token and not force_userinfo_endpoint
    if is_read_from_id_token:
        raw_userinfo = token["userinfo"]
    else:
        # Fall back to UserInfo endpoint
        access_token = token.get("access_token")
        if not access_token:
            raise ValueError("No access_token provided to fetch userinfo.")
        server_metadata = await oauth_client.client.load_server_metadata()
        userinfo_endpoint = server_metadata.get("userinfo_endpoint")
        if not userinfo_endpoint:
            raise ValueError(
                "The OIDC provider does not have a userinfo endpoint configured."
            )

        headers = {"Authorization": f"Bearer {access_token}"}

        async with httpx.AsyncClient() as client:
            resp = await client.get(userinfo_endpoint, headers=headers)
            resp.raise_for_status()
            raw_userinfo = resp.json()
    if raw_userinfo is None:
        raise ValueError("Could not extract userinfo.")
    log.debug(f"raw_userinfo {raw_userinfo}")

    userinfo = UserInfoOidc.from_raw_userinfo(raw_userinfo, oauth_client.config)
    if is_read_from_id_token and userinfo.groups is None:
        # Some providers send the groups only through the userinfo endpoint (e.g. a Keycloak
        # group mapper not added to the ID token). The token refresh reads them there too;
        # without the same fallback here a login would sync nothing and the first refresh
        # would then apply the groups, so removed rights would outlive a fresh login.
        userinfo.groups = await read_groups_from_userinfo_endpoint(
            oauth_client, token, "at login"
        )
    return userinfo
