"""Accounts, password logins, studies and grants from provisioning files
(`APP_PROVISIONING_DATA_YAML_FILES`).

Every entry in a provisioning file is created at start if it is missing, otherwise it is left
alone. Creating one of these writes an audit event with the actor kind `config`, like the same
change through the API would; an entry that exists already writes nothing.

A grant carries the source `provisioning` and can be revoked in MedLog like a manual grant; as
long as it stays in the file, the next start gives it again (with an audit event).
"""

from medlogserver.access.audit import audit_event_without_user, grant_audit_fields
from medlogserver.access.roles import ROLES, GrantScope, GrantSource
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.db.study import NameOrKeyConflict, StudyCRUD
from medlogserver.db.user import UserCRUD
from medlogserver.db.user_auth import UserAuthCRUD
from medlogserver.log import get_logger
from medlogserver.model.access_grant import (
    AccessGrant,
    AccessGrantProvisioning,
    AuditAction,
    AuditActorKind,
)
from medlogserver.model.study import StudyCreate
from medlogserver.model.user import UserCreate
from medlogserver.model.user_auth import UserAuthCreate

log = get_logger()


class ProvisioningFileError(ValueError):
    """A provisioning file contains an entry that can not be loaded. Stops the start: a
    silently skipped grant would leave someone without the access the file promises."""


class _CreatedConcurrently(Exception):
    """Another process starting at the same time created the same grant first."""


class _AlreadyProvisioned(Exception):
    """The account or study of the entry exists already, so provisioning leaves it alone."""


# Tells these events apart from other changes with the actor kind `config`, such as the
# account of ADMIN_USER_NAME.
_PROVISIONING_DETAILS = {"via": "provisioning"}


async def provision_user(entry: UserCreate, user_crud: UserCRUD) -> bool:
    """Create the account if neither its id nor its user name is taken. Whether it was
    created."""
    event = audit_event_without_user(
        AuditActorKind.CONFIG,
        AuditAction.USER_CREATED,
        details={"user_name": entry.user_name, "with_password": False, **_PROVISIONING_DETAILS},
    )
    try:
        await user_crud.create_with_password(
            entry, None, event, exception_if_exists=_AlreadyProvisioned()
        )
    except _AlreadyProvisioned:
        return False
    log.info(f"Provisioning created the account '{entry.user_name}'.")
    return True


async def provision_password_login(
    entry: UserAuthCreate, user_auth_crud: UserAuthCRUD, user_crud: UserCRUD
) -> bool:
    """Create the basic password login unless the account has one already. Whether it was
    created."""
    user = await user_crud.get(entry.user_id, show_deactivated=True)
    if user is None:
        raise ProvisioningFileError(
            f"No user with id '{entry.user_id}'. Provision the user before its password login."
        )
    event = audit_event_without_user(
        AuditActorKind.CONFIG,
        AuditAction.PASSWORD_SET,
        target_user_id=user.id,
        details={"user_name": user.user_name, **_PROVISIONING_DETAILS},
    )
    created = await user_auth_crud.create_password_login_with_audit_event_unless_exists(
        entry, event
    )
    if created is None:
        return False
    log.info(f"Provisioning set a password for the account '{user.user_name}'.")
    return True


async def provision_study(entry: StudyCreate, study_crud: StudyCRUD) -> bool:
    """Create the study if neither its id, its name nor its key is taken. Whether it was
    created."""
    if entry.id is not None and await study_crud.get(entry.id, show_deactivated=True):
        return False
    event = audit_event_without_user(
        AuditActorKind.CONFIG, AuditAction.STUDY_CREATED, details=dict(_PROVISIONING_DETAILS)
    )
    already_provisioned = _AlreadyProvisioned()
    try:
        study = await study_crud.create_with_audit_event(
            entry,
            event,
            conflicts=NameOrKeyConflict(
                name_taken=already_provisioned, key_taken=already_provisioned
            ),
        )
    except _AlreadyProvisioned:
        return False
    log.info(f"Provisioning created the study '{study.display_name}' ({study.key}).")
    return True


def assert_provisioned_grant_is_valid(entry: AccessGrantProvisioning) -> GrantScope:
    role = ROLES.get(entry.role)
    if role is None:
        raise ProvisioningFileError(
            f"Unknown role '{entry.role}'. Known roles: {', '.join(sorted(ROLES))}."
        )
    try:
        scope = GrantScope(entry.scope)
    except ValueError:
        raise ProvisioningFileError(
            f"Unknown scope '{entry.scope}'. Known scopes: "
            f"{', '.join(scope.value for scope in GrantScope)}."
        )
    if scope not in role.allowed_scopes:
        raise ProvisioningFileError(
            f"The role '{entry.role}' can not be given with the scope '{scope}'. Allowed: "
            f"{', '.join(sorted(allowed.value for allowed in role.allowed_scopes))}."
        )
    if (scope == GrantScope.STUDY) != (entry.study_id is not None):
        raise ProvisioningFileError("`study_id` is set exactly when the scope is 'study'.")
    return scope


async def provision_grant(
    entry: AccessGrantProvisioning,
    grant_crud: AccessGrantCRUD,
    user_crud: UserCRUD,
    study_crud: StudyCRUD,
) -> bool:
    """Create the grant if it is missing. Whether it was created."""
    scope = assert_provisioned_grant_is_valid(entry)
    user = await user_crud.get(entry.user_id, show_deactivated=True)
    if user is None:
        raise ProvisioningFileError(
            f"No user with id '{entry.user_id}'. Provision the user before its grants."
        )
    study_key = None
    if entry.study_id is not None:
        study = await study_crud.get(entry.study_id, show_deactivated=True)
        if study is None:
            raise ProvisioningFileError(
                f"No study with id '{entry.study_id}'. Provision the study before its grants."
            )
        study_key = study.key
    existing = await grant_crud.find_same_grant(
        user.id, entry.role, scope, entry.study_id, GrantSource.PROVISIONING
    )
    if existing is not None:
        return False
    grant = AccessGrant(
        user_id=user.id,
        role=entry.role,
        scope=scope,
        study_id=entry.study_id,
        source=GrantSource.PROVISIONING,
    )
    event = audit_event_without_user(
        AuditActorKind.CONFIG,
        AuditAction.GRANT_CREATED,
        **grant_audit_fields(grant, user.user_name, study_key),
    )
    try:
        await grant_crud.create_with_audit_event(
            grant, event, exception_if_taken=_CreatedConcurrently()
        )
    except _CreatedConcurrently:
        return False
    log.info(
        f"Provisioning gave '{user.user_name}' the role '{entry.role}' ({scope}"
        f"{f', study {study_key}' if study_key else ''})."
    )
    return True
