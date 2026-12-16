"""Who may change the account of someone else.

* Accounts holding an instance or all-studies grant (administrators, user managers, study
  coordinators, exporters of all studies) are changed only by administrators, so an account
  is only ever changed by someone with at least the same reach.
* A password is set on an account that logs in through an identity provider only by an
  administrator: a password adds a second way into that account.
* Nobody deactivates their own account, and the last administrator is not deactivated.

"Administrator" is checked as `access.grant_global`, the capability only the admin role holds.
`is_privileged_account` loads the grants of the target through the CRUD, the rules are pure.
"""

import datetime
from typing import Any, Dict, Iterable, List
import uuid

from medlogserver.access import errors
from medlogserver.access.capabilities import Capability
from medlogserver.access.context import load_grants_of_user
from medlogserver.access.grants import lock_admin_grants, permanent_admin_ids
from medlogserver.access.guards import InHandlerCheck
from medlogserver.access.resolver import (
    EffectiveAccess,
    GrantInput,
    GrantScope,
    is_grant_expired,
)
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.model._base_model import get_now_datetime_witout_timezone
from medlogserver.model.user import User

OIDC_AUTH_SOURCE = "oidc"


def holds_global_grant(grants: Iterable[GrantInput], now: datetime.datetime) -> bool:
    """Whether any unexpired grant reaches beyond single studies. Independent of whether the
    account is active: a deactivated administrator account stays protected."""
    return any(
        GrantScope(grant.scope) in (GrantScope.INSTANCE, GrantScope.ALL_STUDIES)
        and not is_grant_expired(grant, now)
        for grant in grants
    )


async def is_privileged_account(grant_crud: AccessGrantCRUD, user: User) -> bool:
    grants = await load_grants_of_user(grant_crud, user)
    return holds_global_grant(grants, get_now_datetime_witout_timezone())


def logs_in_through_identity_provider(user: User) -> bool:
    return user.last_oidc_login_at is not None or user.expected_auth_source == OIDC_AUTH_SOURCE


def assert_can_change_account(check: InHandlerCheck, target_is_privileged: bool) -> None:
    """Profile, deactivation and tokens of another account. Call after `user.manage` was
    checked and the target was loaded."""
    if target_is_privileged and not check.has_global(Capability.ACCESS_GRANT_GLOBAL):
        raise errors.privileged_target(
            "Dieses Konto hat Rechte über einzelne Studien hinaus (zum Beispiel Administration, "
            "Benutzerverwaltung oder Studienkoordination). Nur die Administration kann es ändern."
        )


def assert_can_set_password(
    check: InHandlerCheck, target: User, target_is_privileged: bool
) -> None:
    assert_can_change_account(check, target_is_privileged)
    if logs_in_through_identity_provider(target) and not check.has_global(
        Capability.ACCESS_GRANT_GLOBAL
    ):
        raise errors.privileged_target(
            "Dieses Konto meldet sich über einen externen Anmeldedienst (OpenID Connect) an. "
            "Ein zusätzliches Passwort kann nur die Administration setzen."
        )


def assert_not_deactivating_own_account(caller_id: uuid.UUID, target_id: uuid.UUID) -> None:
    if str(caller_id) == str(target_id):
        raise errors.self_action(
            "Das eigene Konto kann nicht deaktiviert werden. Das kann eine andere Person aus "
            "der Administration tun."
        )


async def assert_not_deactivating_the_last_admin(
    grant_crud: AccessGrantCRUD, target: User, now: datetime.datetime
) -> None:
    """Call in the transaction that deactivates `target`: the admin grants stay locked until
    it ends."""
    await lock_admin_grants(grant_crud)
    admins = await permanent_admin_ids(grant_crud, now)
    if uuid.UUID(str(target.id)) in admins and len(admins) == 1:
        raise errors.last_admin(
            "Dieses Konto ist die letzte aktive Administration und kann nicht deaktiviert "
            "werden. Vorher muss eine andere Person die Rolle Administration bekommen."
        )


async def describe_live_grants(
    grant_crud: AccessGrantCRUD, target: User, now: datetime.datetime
) -> List[Dict[str, Any]]:
    """The unexpired stored grants of `target`: what applies again on reactivation."""
    return [
        {
            "grant_id": str(grant.id),
            "role": grant.role,
            "scope": grant.scope,
            "study_id": str(grant.study_id) if grant.study_id else None,
            "source": grant.source,
        }
        for grant in await grant_crud.list_by_user(target.id)
        if grant.expires_at is None or grant.expires_at > now
    ]


def may_use_user_directory(access: EffectiveAccess) -> bool:
    """Full accounts need `user.read`. Whoever manages access to some study may still find
    accounts by name, to give them a role there."""
    return access.has_global(Capability.USER_READ) or access.has_any_study(Capability.ACCESS_MANAGE)


def assert_may_use_user_directory(check: InHandlerCheck) -> None:
    """The same rule as `may_use_user_directory`, as the check of the directory route."""
    if not check.has_global(Capability.USER_READ):
        check.require_any_study(Capability.ACCESS_MANAGE)
