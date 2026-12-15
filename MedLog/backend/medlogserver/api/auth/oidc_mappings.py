from medlogserver.access.oidc_sync import sync_provider_grants_of_user
from medlogserver.api.auth.utils import (
    OAuthContainer,
    OidcRefreshResult,
    read_groups_after_refresh,
)
from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model.user import User, UserUpdateByAdmin
from medlogserver.model.user_info_oidc import UserInfoOidc

from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.db.user import UserCRUD

log = get_logger()
config = Config()


async def update_profile_from_oidc_userinfo(
    user: User, userinfo: UserInfoOidc, user_crud: UserCRUD
) -> User:
    """Display name, email and its verification state follow the provider at every login
    (issue #308)."""
    new_display_name = userinfo.name or user.display_name
    new_email = userinfo.email or user.email
    if (
        new_display_name == user.display_name
        and new_email == user.email
        and userinfo.email_verified == user.is_email_verified
    ):
        return user
    log.info(f"Updating profile for user '{user.user_name}' via OIDC userinfo sync")
    return await user_crud.update(
        UserUpdateByAdmin(
            display_name=new_display_name,
            email=new_email,
            is_email_verified=userinfo.email_verified,
        ),
        user_id=user.id,
    )


async def sync_grants_from_oidc_groups(
    user: User,
    userinfo: UserInfoOidc,
    provider_config: Config.OpenIDConnectProvider,
    *,
    grant_crud: AccessGrantCRUD,
    audit_crud: AccessAuditEventCRUD,
    study_crud: StudyCRUD,
    trigger: str,
) -> None:
    """Bring the grants this provider owns in line with the groups in `userinfo`."""
    await sync_provider_grants_of_user(
        user,
        userinfo.groups,
        config.get_oidc_provider_mapping(provider_config),
        grant_crud=grant_crud,
        audit_crud=audit_crud,
        study_crud=study_crud,
        auto_create_studies=provider_config.AUTO_CREATE_STUDY_FROM_MAPPING,
        trigger=trigger,
    )


async def sync_grants_after_token_refresh(
    oauth_client: OAuthContainer, refresh: OidcRefreshResult, session
) -> None:
    """After a successful refresh of a browser session's access token, bring the grants of
    the provider in line with the groups the provider reports now. It runs before the
    request loads its access context, so the same request already sees the new rights.

    Runs once per access token lifetime and login: only an expired token is refreshed."""
    provider_config = oauth_client.config
    if not provider_config.RESYNC_GROUPS_ON_REFRESH:
        return
    groups = await read_groups_after_refresh(oauth_client, refresh)
    # `get` hides deactivated users, who are refused right after this anyway.
    user = await UserCRUD(session).get(refresh.user_auth.user_id)
    if user is None:
        return
    await sync_provider_grants_of_user(
        user,
        groups,
        config.get_oidc_provider_mapping(provider_config),
        grant_crud=AccessGrantCRUD(session),
        audit_crud=AccessAuditEventCRUD(session),
        study_crud=StudyCRUD(session),
        auto_create_studies=provider_config.AUTO_CREATE_STUDY_FROM_MAPPING,
        trigger="token_refresh",
    )
