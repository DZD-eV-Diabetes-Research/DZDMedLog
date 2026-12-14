"""Who may change the account of someone else.

* Accounts holding an instance or all-studies grant (administrators, user managers, study
  coordinators, exporters of all studies) are changed only by administrators, so an account
  is only ever changed by someone with at least the same reach.
* A password is set on an account that logs in through an identity provider only by an
  administrator: a password adds a second way into that account.
* Nobody deactivates their own account.

"Administrator" is checked as `access.grant_global`, the capability only the admin role holds.
`is_privileged_account` loads the grants of the target through the CRUD, the rules are pure.
"""

import datetime
from typing import Iterable
import uuid

from medlogserver.access import errors
from medlogserver.access.capabilities import Capability
from medlogserver.access.context import load_grants_of_user
from medlogserver.access.guards import InHandlerCheck
from medlogserver.access.resolver import GrantInput, GrantScope, is_grant_expired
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
