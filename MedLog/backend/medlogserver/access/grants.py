"""Rules for granting and revoking roles.

* Nobody grants or widens their own rights, administrators included. Giving up one's own
  manual grants is allowed, except for the last active administrator.
* A role on one study needs `access.manage` on that study. Any study role may be granted there.
* Instance and all-studies roles need `access.grant_global` (administrators only).
* The target account must exist and be active; the role must exist and fit the scope.
* Grants from an identity provider or the configuration are not revoked through the API.
* The last active administrator can not be revoked, and an expiring administrator grant needs
  another administrator grant without expiry.
* When the identity provider manages rights (`idp` mode), manual grants are refused, except a
  time limited emergency grant by an administrator, with a reason.
* Every change writes one audit event in the same transaction.
"""

from typing import Dict

from medlogserver.access.capabilities import Capability
from medlogserver.access.mode import AccessManagementMode
from medlogserver.access.resolver import EffectiveAccess
from medlogserver.access.roles import GrantScope, RoleDefinition


def may_grant_in_scope(
    access: EffectiveAccess, scope: GrantScope, mode: AccessManagementMode
) -> bool:
    """Whether the caller may grant some role in `scope` (for scope study: on at least one
    study). In `idp` mode only administrators may, as an emergency grant."""
    holds_grant_global = access.has_global(Capability.ACCESS_GRANT_GLOBAL)
    if mode == AccessManagementMode.IDP:
        return holds_grant_global
    if scope == GrantScope.STUDY:
        return access.has_any_study(Capability.ACCESS_MANAGE)
    return holds_grant_global


def grantable_scopes(
    access: EffectiveAccess, role: RoleDefinition, mode: AccessManagementMode
) -> Dict[str, bool]:
    return {
        str(scope): may_grant_in_scope(access, scope, mode) for scope in sorted(role.allowed_scopes)
    }
