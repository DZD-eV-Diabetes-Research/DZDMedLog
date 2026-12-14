"""Rights from the old role and permission storage, as virtual grants.

Until the old storage is removed, several writers still put rights only into `user.roles` and
`study_permission`: the bootstrap admin, the OIDC group mapping, the old study permission
routes, the user routes that take roles, and provisioning. The access context reads both the
stored grants and these old rows, so a right given or taken away through an old path takes
effect at once. The translation follows the access grant migration (revision `a9b0c1d2e3f4`):

* a role string gives a grant only if it equals the configured `ADMIN_ROLE_NAME` or
  `USERMANAGER_ROLE_NAME` (the admin name wins if both are the same),
* a study permission row gives the role of its highest flag (admin, interviewer, viewer); the
  lower flags are part of the higher role anyway.

The migration keeps its own frozen copy of these rules (revisions never import app code);
`tests_access_migration.py` checks that both give the same rights.

Virtual grants carry the source `legacy` and no grant id. They are never stored.
"""

from typing import Iterable, List, Optional, Protocol
import uuid

from medlogserver.access.resolver import GrantInput
from medlogserver.access.roles import GrantScope, GrantSource, RoleKey


class StudyPermissionRow(Protocol):
    study_id: uuid.UUID
    is_study_viewer: bool
    is_study_interviewer: bool
    is_study_admin: bool


def role_for_role_string(
    role_string: str, admin_role_name: str, usermanager_role_name: str
) -> Optional[RoleKey]:
    if role_string == admin_role_name:
        return RoleKey.ADMIN
    if role_string == usermanager_role_name:
        return RoleKey.USER_MANAGER
    return None


def role_for_study_permission(row: StudyPermissionRow) -> Optional[RoleKey]:
    if row.is_study_admin:
        return RoleKey.STUDY_ADMIN
    if row.is_study_interviewer:
        return RoleKey.INTERVIEWER
    if row.is_study_viewer:
        return RoleKey.VIEWER
    return None


def grants_from_legacy_rights(
    role_strings: Optional[Iterable[str]],
    study_permissions: Iterable[StudyPermissionRow],
    admin_role_name: str,
    usermanager_role_name: str,
) -> List[GrantInput]:
    """The virtual grants that `user.roles` and the study permission rows of one user give."""
    grants: List[GrantInput] = []
    for role_string in role_strings or []:
        role = role_for_role_string(role_string, admin_role_name, usermanager_role_name)
        if role is not None:
            grants.append(
                GrantInput(role=role, scope=GrantScope.INSTANCE, source=GrantSource.LEGACY)
            )
    for row in study_permissions:
        role = role_for_study_permission(row)
        if role is not None:
            grants.append(
                GrantInput(
                    role=role,
                    scope=GrantScope.STUDY,
                    source=GrantSource.LEGACY,
                    study_id=row.study_id,
                )
            )
    return grants
