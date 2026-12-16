"""The local administrator account from the configuration (`ADMIN_USER_NAME`).

At every start it exists and holds the `admin` role with source `config`. That grant never
ends and can not be revoked through the API, so the instance always keeps one administrator.
Only the current `ADMIN_USER_NAME` holds such a grant: after a change of the setting, the
previous account keeps its login and other grants, but not the config admin grant.
"""

from medlogserver.access.audit import audit_event_without_user, grant_audit_fields
from medlogserver.access.mode import (
    AccessManagementMode,
    get_access_management_mode,
    get_break_glass_max_days,
)
from medlogserver.access.roles import GrantScope, GrantSource, RoleKey
from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model.access_grant import (
    AccessAuditEvent,
    AccessGrant,
    AuditAction,
    AuditActorKind,
)
from medlogserver.model.user import User, UserCreate

log = get_logger()


class _CreatedConcurrently(Exception):
    """Another process starting at the same time created the same row first."""


async def ensure_bootstrap_admin(config: Config, user_crud, grant_crud) -> User:
    """Create the account if missing, give it the config admin grant if missing, and take
    config admin grants from every other account. Each change writes its audit event."""
    admin = await _get_or_create_bootstrap_account(config, user_crud)
    await _remove_config_admin_grants_of_other_accounts(config, grant_crud, admin)
    await _give_config_admin_grant(grant_crud, admin)
    if admin.deactivated:
        # Startup does not undo a decision of another administrator. The command line is
        # the way back in.
        log.warning(
            f"The administrator account '{admin.user_name}' (ADMIN_USER_NAME) is deactivated "
            f"and can not log in. To reactivate it run inside the container: "
            f"{reactivation_command(config, admin.user_name)}"
        )
    return admin


def reactivation_command(config: Config, user_name: str) -> str:
    """The command line refuses a grant without an end in idp mode, so the command shown must
    carry one there."""
    command = (
        f"python ./main.py access grant --user {user_name} --role admin --reason '<why>' "
        "--reactivate"
    )
    if get_access_management_mode(config) == AccessManagementMode.IDP:
        command += (
            f" --expires <end, ISO 8601, at most {get_break_glass_max_days(config)} days ahead>"
        )
    return command


async def _get_or_create_bootstrap_account(config: Config, user_crud) -> User:
    admin = await user_crud.get_by_user_name(config.ADMIN_USER_NAME, show_deactivated=True)
    if admin is not None:
        return admin
    log.info(f"Creating the administrator account '{config.ADMIN_USER_NAME}' (ADMIN_USER_NAME)")
    try:
        return await user_crud.create_with_password(
            UserCreate(user_name=config.ADMIN_USER_NAME, email=config.ADMIN_USER_EMAIL),
            config.ADMIN_USER_PW.get_secret_value(),
            audit_event_without_user(
                AuditActorKind.CONFIG,
                AuditAction.USER_CREATED,
                details={"user_name": config.ADMIN_USER_NAME, "with_password": True},
            ),
            exception_if_exists=_CreatedConcurrently(),
        )
    except _CreatedConcurrently:
        return await user_crud.get_by_user_name(config.ADMIN_USER_NAME, show_deactivated=True)


async def _remove_config_admin_grants_of_other_accounts(
    config: Config, grant_crud, admin: User
) -> None:
    for grant, holder in await grant_crud.list_with_holders_by_role_and_source(
        RoleKey.ADMIN, GrantSource.CONFIG
    ):
        if grant.user_id == admin.id:
            continue
        log.warning(
            f"'{holder.user_name}' held the administrator role from the configuration, but "
            f"ADMIN_USER_NAME is now '{admin.user_name}'. That grant is removed; the account "
            f"and its other grants stay."
        )
        await grant_crud.delete_with_audit_event(
            grant,
            audit_event_without_user(
                AuditActorKind.CONFIG,
                AuditAction.GRANT_REVOKED,
                **grant_audit_fields(
                    grant,
                    holder.user_name,
                    None,
                    {"admin_user_name": admin.user_name, "reason": "admin_user_name_changed"},
                ),
            ),
        )


async def _give_config_admin_grant(grant_crud, admin: User) -> None:
    existing = await grant_crud.find_same_grant(
        admin.id, RoleKey.ADMIN, GrantScope.INSTANCE, None, GrantSource.CONFIG
    )
    if existing is not None:
        return
    grant = AccessGrant(
        user_id=admin.id,
        role=RoleKey.ADMIN,
        scope=GrantScope.INSTANCE,
        source=GrantSource.CONFIG,
    )
    event: AccessAuditEvent = audit_event_without_user(
        AuditActorKind.CONFIG,
        AuditAction.GRANT_CREATED,
        **grant_audit_fields(grant, admin.user_name, None),
    )
    try:
        await grant_crud.create_with_audit_event(
            grant, event, exception_if_taken=_CreatedConcurrently()
        )
    except _CreatedConcurrently:
        pass
