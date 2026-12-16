from typing import Optional, Union, List, Annotated, Literal
import uuid
from urllib.parse import urlencode
from pydantic import BaseModel, Field, ValidationError
from datetime import datetime, timezone
from fastapi import FastAPI, Request, Depends, Response, HTTPException, status
from fastapi.responses import RedirectResponse, JSONResponse
from sqlmodel import SQLModel, Session, create_engine, select
from authlib.integrations.starlette_client import OAuth

from pydantic import BaseModel, Field
from fastapi import (
    Request,
    Depends,
    HTTPException,
    status,
    Security,
    APIRouter,
    Form,
)
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.security import OAuth2PasswordRequestForm, HTTPAuthorizationCredentials
from medlogserver.access.audit import own_account_audit_event
from medlogserver.access.errors import user_name_reserved_for_configured_admin
from medlogserver.access.first_oidc_login import (
    audit_events_of_removed_local_access,
    keep_grant_of_last_admin,
    plan_first_oidc_login_into_local_account,
)
from medlogserver.access.guards import public
from authlib.integrations.base_client.errors import OAuthError

from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model.auth_scheme_info import AuthSchemeInfo
from medlogserver.db.user import UserCRUD
from medlogserver.model.access_grant import AccessAuditEvent, AuditAction, AuditActorKind
from medlogserver.model.user import User, UserCreate, UserRegisterAPI
from medlogserver.db.user_auth import UserAuthCRUD
from medlogserver.db.user_session import UserSessionCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
from medlogserver.api.access_refusal_docs import access_denied_response
from medlogserver.api.auth.oidc_mappings import (
    sync_grants_from_oidc_groups,
    update_profile_from_oidc_userinfo,
)
from medlogserver.model.user_auth import (
    UserAuth,
    UserAuthCreate,
    AllowedAuthSchemeType,
    OidcTokenDecryptionError,
)

from medlogserver.model.user_session import UserSession, UserSessionCreate
from medlogserver.api.auth.security import (
    SESSION_COOKIE_NAME,
    oauth_clients,
    get_current_user,
    api_token_security,
    not_authenticated_exception,
)
from medlogserver.api.auth.utils import (
    get_userinfo_from_token_or_endpoint,
    get_access_token_expires_at_value_from_token,
    generate_client_session_id,
    validate_api_token,
)

log = get_logger()
config = Config()


def is_safe_target_path(target_path: str) -> bool:
    """True for a site-root-relative path that cannot leave this deployment.

    "//evil.com" and "/\\evil.com" start with a slash but are protocol-relative
    URLs that a browser resolves to an external origin, so a startswith("/")
    check alone is not enough to prevent an open redirect.
    """
    if not target_path.startswith("/"):
        return False
    if target_path.startswith("//") or target_path.startswith("/\\"):
        return False
    return True


def client_redirect_url(target_path: Optional[str]) -> str:
    """Absolute URL on the web client to send the browser to after login.

    When this runs the browser sits on the *server's* origin: either the login
    form posted there, or the OIDC provider redirected there. A bare path would
    therefore resolve against the server. In a split deployment - a Nuxt dev
    server on :3000 in front of the backend on :8888 - that drops the user on
    the wrong app, serving whatever stale bundle the backend has on disk.

    CLIENT_URL is the web client's origin and defaults to the server's own URL,
    so bundled deployments are unaffected.
    """
    if not target_path or not is_safe_target_path(target_path):
        if target_path:
            log.warning(f"Refused unsafe login target path: '{target_path}'")
        target_path = "/"
    return f"{str(config.CLIENT_URL).rstrip('/')}{target_path}"


fast_api_auth_base_router: APIRouter = APIRouter()


class APIToken(BaseModel):
    access_token: str
    token_type: str = "Bearer"


@fast_api_auth_base_router.get("/auth/list", dependencies=[Security(public)], response_model=List[AuthSchemeInfo])
async def list_available_login_schemes(request: Request):
    log.debug(f"request.headers: {request.headers}")
    schemes: List[AuthSchemeInfo] = []
    if config.AUTH_BASIC_LOGIN_IS_ENABLED:
        schemes.append(
            AuthSchemeInfo(
                display_name="Local Login",
                provider_slug=None,
                auth_type=AllowedAuthSchemeType.basic,
                login_endpoint=str(request.url_for("auth_basic_login_session_based")),
                registration_endpoint=str(request.url_for("auth_basic_register")),
            )
        )
    for oidc_conf in config.AUTH_OIDC_PROVIDERS:
        provider_slug = oidc_conf.get_provider_name_slug()
        schemes.append(
            AuthSchemeInfo(
                display_name=oidc_conf.PROVIDER_DISPLAY_NAME,
                provider_slug=provider_slug,
                auth_type=AllowedAuthSchemeType.oidc,
                login_endpoint=str(
                    request.url_for(
                        "auth_oidc_login_session_based", provider_slug=provider_slug
                    )
                ),
                auto_login=oidc_conf.AUTO_LOGIN,
            )
        )
    return schemes


@fast_api_auth_base_router.post("/auth/basic/register", dependencies=[Security(public)])
async def auth_basic_register(
    request: Request,
    password: str,
    password_repeat: str,
    user_data: UserRegisterAPI = Depends(),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
):
    if (
        not config.AUTH_BASIC_LOGIN_IS_ENABLED
        or not config.AUTH_BASIC_USER_DB_REGISTER_ENABLED
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Basic password login is disabled or registration is disabled.",
        )
    if password != password_repeat:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Passwords do not match.",
        )
    await user_crud.create_with_password(
        UserCreate(**user_data.model_dump(), is_email_verified=False),
        password,
        AccessAuditEvent(
            actor_kind=AuditActorKind.USER,
            action=AuditAction.USER_CREATED,
            details={
                "user_name": user_data.user_name,
                "with_password": True,
                "self_registered": True,
            },
        ),
        exception_if_exists=HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Den Benutzernamen „{user_data.user_name}“ gibt es bereits.",
        ),
        actor_is_the_new_user=True,
    )


class BasicLoginBody(BaseModel):
    username: str
    password: str


@fast_api_auth_base_router.post(
    "/auth/basic/login/session",
    dependencies=[Security(public)],
    description="Cookie based session login.",
    response_class=RedirectResponse,
    response_description="Set session cookie and redirect to `target_path` page or start page.",
)
async def auth_basic_login_session_based(
    request: Request,
    login: BasicLoginBody,
    target_path: Optional[str] = None,
    user_auth_crud: UserAuthCRUD = Depends(UserAuthCRUD.get_crud),
    user_session_crud: UserSessionCRUD = Depends(UserSessionCRUD.get_crud),
) -> RedirectResponse:
    login_wrong_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Login failed",
    )
    if not config.AUTH_BASIC_LOGIN_IS_ENABLED:
        raise login_wrong_exception

    user_auth: UserAuth = await user_auth_crud.get_basic_auth_source_by_user_name(
        user_name=login.username, raise_exception_if_none=login_wrong_exception
    )
    user_auth.verify_password(
        login.password, raise_exception_if_wrong=login_wrong_exception
    )
    new_session_name = generate_client_session_id(request)
    new_session = UserSessionCreate(
        user_id=user_auth.user_id,
        user_auth_id=user_auth.id,
        display_name=new_session_name,
    )
    user_session: UserSession = await user_session_crud.create(new_session)
    response = RedirectResponse(
        url=client_redirect_url(target_path),
        status_code=status.HTTP_303_SEE_OTHER,
    )

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=str(user_session.id),
        httponly=True,
        secure=config.SET_SESSION_COOKIE_SECURE,
        samesite="Lax",
    )
    return response


@fast_api_auth_base_router.post("/auth/basic/login/token", dependencies=[Security(public)], response_model=APIToken)
async def auth_basic_login_token_based(
    request: Request,
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    user_auth_crud: UserAuthCRUD = Depends(UserAuthCRUD.get_crud),
):
    login_failed_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail="Login failed"
    )
    # Same answer as the session login: a disabled login method must not tell whether the
    # credentials are right.
    if not config.AUTH_BASIC_LOGIN_IS_ENABLED:
        raise login_failed_exception
    user = await user_crud.get_by_user_name_or_email(
        form_data.username, raise_exception_if_none=login_failed_exception
    )
    user_auth = await user_auth_crud.get_basic_auth_source_by_user_id(
        user_id=user.id, raise_exception_if_none=login_failed_exception
    )

    user_auth.verify_password(
        form_data.password, raise_exception_if_wrong=login_failed_exception
    )
    token_expires_at_epoch_time = None
    if config.API_TOKEN_DEFAULT_EXPIRY_TIME_MINUTES:
        token_expires_at_epoch_time = int(
            datetime.now().timestamp()
            + config.API_TOKEN_DEFAULT_EXPIRY_TIME_MINUTES * 60
        )
    user_auth_token = UserAuthCreate(
        user_id=user.id,
        auth_source_type=AllowedAuthSchemeType.api_token,
        expires_at_epoch_time=token_expires_at_epoch_time,
        api_token_source_user_auth_id=user_auth.id,
    )
    user_auth_token.generate_api_token()
    api_token_response = APIToken(access_token=user_auth_token.get_api_token())

    # the token get hashed when writen into the DB and will never be seen in plaintext in the backend after this function
    await user_auth_crud.create(user_auth_token)
    return api_token_response


@fast_api_auth_base_router.get(
    "/auth/oidc/login/{provider_slug}/session",
    dependencies=[Security(public)],
    response_class=RedirectResponse,
    response_description="Redirect to external OpenIDConnect provider authentikation endpoint. . After coming back the callback endpoint will set a session cookie and redirect to the webapp.",
)
async def auth_oidc_login_session_based(
    request: Request,
    provider_slug: str,
    target_path: Optional[str] = None,
):
    return await auth_oidc_login(
        request=request,
        provider_slug=provider_slug,
        target_path=target_path,
        method="session",
    )


@fast_api_auth_base_router.get(
    "/auth/oidc/login/{provider_slug}/token",
    dependencies=[Security(public)],
    response_class=RedirectResponse,
    response_description="Redirect to external OpenIDConnect provider authentikation endpoint. After coming back the callback endpoint will return an API access token.",
)
async def auth_oidc_login_token_based(
    request: Request,
    provider_slug: str,
    target_path: Optional[str] = None,
):
    return await auth_oidc_login(
        request=request,
        provider_slug=provider_slug,
        target_path=target_path,
        method="token",
    )


async def auth_oidc_login(
    request: Request,
    provider_slug: str,
    target_path: Optional[str] = None,
    method: Literal["session", "token"] = "session",
):
    oauth_client = oauth_clients[provider_slug].client
    redirect_uri = request.url_for("auth_oidc_callback", provider_slug=provider_slug)
    log.debug(f"redirect_uri: {redirect_uri}")
    # Retrieve the original path from session
    request.session["target_path"] = target_path or "/"
    if method == "session":
        request.session["login_type"] = "session"
    return await oauth_client.authorize_redirect(
        request, redirect_uri, target_path=target_path
    )


callback_description = """
Callback endpoint triggered after redirection from the OpenID Connect (OIDC) provider.<br><br>
Depending on the login method used:<br>
- **Session login** (`/auth/oidc/login/{provider_slug}/session`) returns a **307 Redirect** to the `target_path`.<br>
- **Token login** (`/auth/oidc/login/{provider_slug}/token`) returns a **200 OK** with a JSON access token.<br><br>
Supports both browser-based and API-based flows.
"""


@fast_api_auth_base_router.get(
    "/auth/oidc/callback/{provider_slug}",
    dependencies=[Security(public)],
    description=callback_description,
    responses={
        200: {
            "description": "Return an API access token.",
            "model": APIToken,
        },
        307: {
            "description": "Set a session cookie and redirect to the `target_path` given to the login endpoint.",
            "content": {
                "application/json": {
                    "example": None  # Swagger UI requires a content key to render this, even if empty
                }
            },
        },
        status.HTTP_403_FORBIDDEN: access_denied_response(
            "The user name of the provider is the name of the administrator account from the "
            "configuration (`ADMIN_USER_NAME`, reason `managed_by_config`)."
        ),
    },
)
async def auth_oidc_callback(
    request: Request,
    provider_slug: str,
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    user_session_crud: UserSessionCRUD = Depends(UserSessionCRUD.get_crud),
    user_auth_crud: UserAuthCRUD = Depends(UserAuthCRUD.get_crud),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
):
    # Retrieve the original path from session
    target_path: str = request.session.pop("target_path", "/")

    login_type: Literal["token", "session"] = request.session.pop("login_type", "token")
    oauth_client = oauth_clients[provider_slug].client
    oauth_config = oauth_clients[provider_slug].config
    try:
        token = await oauth_client.authorize_access_token(request)
    except OAuthError as e:
        log.error(e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Auth error can not fetch access token from {oauth_client.access_token_url}. Error: {e}",
        )
    userinfo = await get_userinfo_from_token_or_endpoint(token, oauth_clients[provider_slug])
    user_name = oauth_config.get_medlog_user_name(userinfo.preferred_username)
    if user_name == config.ADMIN_USER_NAME:
        # The local administrator account is linked by name only: an account of the same name
        # at the identity provider would log into it.
        log.warning(
            f"Refused OIDC login through '{provider_slug}' with the name of the local "
            f"administrator account '{config.ADMIN_USER_NAME}'."
        )
        raise user_name_reserved_for_configured_admin()
    # An account created in advance (pre-registered) is found here by its name like any
    # other, so the rights granted to it apply from the first login on.
    user = await user_crud.get_by_user_name(user_name=user_name, show_deactivated=True)
    if user is not None and user.deactivated:
        # Deactivation is a local decision the IdP knows nothing about, so it has to be
        # enforced here. Without show_deactivated=True the lookup returns None and the
        # auto-create branch below would try to recreate the user, which dies on the
        # unique user_name constraint (500 instead of 401).
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    if user is None and oauth_config.AUTO_CREATE_AUTHORIZED_USER:
        try:
            user_create = UserCreate.from_oidc_userinfo(userinfo, oauth_config)
        except ValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Can not validate user data: {e}",
            )
        user: User = await user_crud.create_with_password(
            user_create,
            None,
            AccessAuditEvent(
                actor_kind=AuditActorKind.OIDC_SYNC,
                action=AuditAction.USER_CREATED,
                details={
                    "user_name": user_create.user_name,
                    "with_password": False,
                    "provider": oauth_config.get_provider_name_slug(),
                },
            ),
            exception_if_exists=HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Das Konto wird gerade angelegt. Bitte erneut anmelden.",
            ),
        )
    elif user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    else:
        await _remove_local_access_at_first_oidc_login(
            user, oauth_config.get_provider_name_slug(), user_auth_crud, grant_crud
        )
    user = await update_profile_from_oidc_userinfo(user, userinfo, user_crud)
    await sync_grants_from_oidc_groups(
        user,
        userinfo,
        oauth_config,
        grant_crud=grant_crud,
        audit_crud=audit_crud,
        study_crud=study_crud,
        trigger="login",
    )
    # Managed api tokens of OIDC users pause when this gets too old
    # (API_TOKEN_MANAGEMENT_OIDC_LOGIN_MAX_AGE_DAYS)
    await user_crud.set_last_oidc_login_at(
        user.id, datetime.now(tz=timezone.utc).replace(tzinfo=None)
    )
    user_auth = await user_auth_crud.create(
        UserAuthCreate(
            user_id=user.id,
            expires_at_epoch_time=get_access_token_expires_at_value_from_token(token),
            auth_source_type=AllowedAuthSchemeType.oidc,
            oidc_provider_slug=oauth_config.get_provider_name_slug(),
            oidc_token=token,
        )
    )
    user_session: UserSession = await user_session_crud.create(
        UserSessionCreate(
            user_id=user.id,
            user_auth_id=user_auth.id,
            session_name=generate_client_session_id(request=request),
            ip=request.client.host,
            user_agent=request.headers.get("user-agent", "unknown"),
            expires_at_epoch_time=user_auth.expires_at_epoch_time,
        )
    )
    if login_type == "token":
        # we do not need to set a `expires_at_epoch_time` because the OIDC will be checked on every auth call whith OIDC login connected api token
        user_auth_token = UserAuthCreate(
            user_id=user.id,
            auth_source_type=AllowedAuthSchemeType.api_token,
            api_token_source_user_auth_id=user_auth.id,
            expires_at_epoch_time=None,
        )
        user_auth_token.generate_api_token()
        api_token_response = APIToken(access_token=user_auth_token.get_api_token())
        await user_auth_crud.create(user_auth_token)
        return api_token_response

        # the token get hashed when writen into the DB and will never be seen in plaintext in the backend after this function
        await user_auth_crud.create(user_auth_token)

    elif login_type == "session":
        # Set a session cookie (here, just user ID as session token)
        response = RedirectResponse(url=client_redirect_url(target_path))
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=str(user_session.id),
            httponly=True,
            secure=config.SET_SESSION_COOKIE_SECURE,
            samesite="Lax",
        )
        return response


async def _remove_local_access_at_first_oidc_login(
    user: User, provider_slug: str, user_auth_crud: UserAuthCRUD, grant_crud: AccessGrantCRUD
) -> None:
    """The first OIDC login into a local account with a password removes that password, the
    account's managed API tokens and its manual rights beyond single studies (see
    `access/first_oidc_login.py`). Runs before the group sync, which then gives the rights of
    the identity provider."""
    removal = plan_first_oidc_login_into_local_account(
        user,
        await user_auth_crud.list_by_user_id(user.id),
        await grant_crud.list_by_user(user.id),
    )
    if not removal.removes_anything():
        return
    # Locks the admin grants until the removal below commits: both use the request's session.
    removal = await keep_grant_of_last_admin(
        removal, grant_crud, datetime.now(tz=timezone.utc).replace(tzinfo=None)
    )
    if removal.kept_admin_grants:
        log.warning(
            f"First OIDC login through '{provider_slug}' into the local account "
            f"'{user.user_name}': keeping its manual admin grant, because the instance would "
            f"have no active administrator without it. Revoke it once somebody else is "
            f"administrator."
        )
    log.warning(
        f"First OIDC login through '{provider_slug}' into the local account '{user.user_name}': "
        f"removing its password login, {len(removal.managed_api_tokens)} managed API token(s) "
        f"and {len(removal.grants)} manual grant(s) beyond single studies."
    )

    def events_for_applied_changes(removed_login_ids, revoked_token_ids, revoked_grant_ids):
        return audit_events_of_removed_local_access(
            user, provider_slug, removal, removed_login_ids, revoked_token_ids, revoked_grant_ids
        )

    await user_auth_crud.delete_password_logins_managed_tokens_and_grants_with_audit_events(
        password_login_ids=[login.id for login in removal.password_logins],
        managed_api_token_ids=[token.id for token in removal.managed_api_tokens],
        grant_ids=[grant.id for grant in removal.grants],
        events_for_applied_changes=events_for_applied_changes,
    )


async def _stage_token_revoked_by_logout_event(
    token: UserAuth, user_crud: UserCRUD, audit_crud: AccessAuditEventCRUD
) -> None:
    """A managed API token ended by a logout is revoked as through the token management, so
    it gets the same `token_revoked` event; otherwise its history in the log would end with
    `token_created`. Tokens from the token login belong to a login, like a session, and
    the log records neither their creation nor their end."""
    owner = await user_crud.get(token.user_id, show_deactivated=True)
    if owner is None:
        return
    audit_crud.add_to_transaction(
        own_account_audit_event(
            owner,
            AuditAction.TOKEN_REVOKED,
            details={"token_id": str(token.id), "via": "logout"},
            actor_token_id=token.id,
        )
    )


@fast_api_auth_base_router.post("/auth/logout", dependencies=[Security(public)])
async def logout(
    request: Request,
    user_session_crud: UserSessionCRUD = Depends(UserSessionCRUD.get_crud),
    user_auth_crud: UserAuthCRUD = Depends(UserAuthCRUD.get_crud),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
    api_token: Optional[HTTPAuthorizationCredentials] = Depends(api_token_security),
):
    # Session-based logout
    session_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if session_cookie:
        try:
            session_id = uuid.UUID(session_cookie)
        except ValueError:
            session = None
        else:
            session = await user_session_crud.get(session_id)

        if session:
            user_auth = await user_auth_crud.get(session.user_auth_id)
            await user_session_crud.delete(session.id)
            # An OIDC login belongs to this one session and goes with it. A basic login
            # is the user's password record and must survive the logout.
            if (
                user_auth is not None
                and user_auth.auth_source_type == AllowedAuthSchemeType.oidc
            ):
                await user_auth_crud.delete(user_auth.id)
                try:
                    id_token = user_auth.get_decrypted_oidc_token().get("id_token")
                except OidcTokenDecryptionError as e:
                    # Local logout already happened above. Without the id_token we can
                    # still send the user to the provider, just without an id_token_hint.
                    log.warning(f"Logout without id_token_hint: {e}")
                    id_token = None
                oauth_client = oauth_clients[user_auth.oidc_provider_slug]
                server_metadata = await oauth_client.client.load_server_metadata()
                end_session_endpoint = server_metadata.get("end_session_endpoint")

                if end_session_endpoint:
                    params = {
                        "post_logout_redirect_uri": f"{str(config.CLIENT_URL).rstrip('/')}/"
                    }
                    if id_token:
                        params["id_token_hint"] = id_token
                    end_session_url = f"{end_session_endpoint}?{urlencode(params)}"
                    response = JSONResponse(
                        content={
                            "message": "Logged out successfully",
                            "end_session_url": end_session_url,
                        }
                    )
                    response.delete_cookie(SESSION_COOKIE_NAME)
                    return response

        response = JSONResponse(content={"message": "Logged out successfully"})
        response.delete_cookie(SESSION_COOKIE_NAME)
        return response

    # API token-based logout: delete only the token record itself. The token id is not a
    # secret (the token management lists it), so the secret has to be verified first.
    if api_token:
        try:
            token_user_auth = await validate_api_token(
                token=api_token.credentials,
                not_authenticated_exception=not_authenticated_exception,
                user_auth_crud=user_auth_crud,
            )
        except HTTPException:
            token_user_auth = None
        if token_user_auth is not None:
            if token_user_auth.is_managed_api_token:
                await _stage_token_revoked_by_logout_event(
                    token_user_auth, user_crud, audit_crud
                )
            await user_auth_crud.delete(id=token_user_auth.id)

    return JSONResponse(content={"message": "Logged out successfully"})
