from typing import TYPE_CHECKING

from medlogserver.access.oidc_sync import sync_provider_grants_of_user
from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model.user import User, UserUpdateByAdmin
from medlogserver.model.user_info_oidc import UserInfoOidc

if TYPE_CHECKING:
    from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
    from medlogserver.db.study import StudyCRUD
    from medlogserver.db.user import UserCRUD

log = get_logger()
config = Config()


async def update_profile_from_oidc_userinfo(
    user: User, userinfo: UserInfoOidc, user_crud: "UserCRUD"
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
    grant_crud: "AccessGrantCRUD",
    audit_crud: "AccessAuditEventCRUD",
    study_crud: "StudyCRUD",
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
