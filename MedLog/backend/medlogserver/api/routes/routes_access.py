"""The access API: what exists, who may do what, and why."""

from typing import Iterable, List
import uuid

from fastapi import APIRouter, Depends, Security

from medlogserver.access.capabilities import CAPABILITIES, Capability
from medlogserver.access.context import AccessContext, get_access_context
from medlogserver.access.errors import role_labels_providing
from medlogserver.access.grants import grantable_scopes
from medlogserver.access.guards import RequireStudy, StudyGuard, login_only
from medlogserver.access.mode import get_access_management_mode
from medlogserver.access.resolver import RoleAssignment, StudyAccess
from medlogserver.access.roles import BUILTIN_ROLES
from medlogserver.model.api_only.access import (
    AccessCatalogRead,
    CapabilityRead,
    GlobalAccessRead,
    MyAccessRead,
    RoleAssignmentRead,
    RoleRead,
    StudyAccessRead,
)

fast_api_access_router: APIRouter = APIRouter()


def _sorted_keys(capabilities: Iterable[Capability]) -> List[str]:
    return sorted(str(capability) for capability in capabilities)


def _assignment_read(assignment: RoleAssignment) -> RoleAssignmentRead:
    return RoleAssignmentRead(
        role=assignment.role,
        scope=str(assignment.scope),
        source=assignment.source,
        grant_id=assignment.grant_id,
        expires_at=assignment.expires_at,
        study_id=assignment.study_id,
    )


def _study_access_read(study_access: StudyAccess) -> StudyAccessRead:
    return StudyAccessRead(
        study_id=study_access.study_id,
        deactivated=study_access.deactivated,
        no_permissions=study_access.no_permissions,
        capabilities=_sorted_keys(study_access.capabilities),
        suppressed_by_deactivation=_sorted_keys(study_access.suppressed_by_deactivation),
        roles=[_assignment_read(assignment) for assignment in study_access.roles],
    )


def can_use_user_directory(context: AccessContext) -> bool:
    return context.access.has_global(Capability.USER_READ) or context.access.has_any_study(
        Capability.ACCESS_MANAGE
    )


@fast_api_access_router.get(
    "/access/catalog",
    response_model=AccessCatalogRead,
    description=(
        "Every capability and every role, with German labels, and which roles the caller may "
        "grant in which scope."
    ),
    dependencies=[Security(login_only)],
)
async def get_access_catalog(
    context: AccessContext = Depends(get_access_context),
) -> AccessCatalogRead:
    mode = get_access_management_mode()
    return AccessCatalogRead(
        capabilities=[
            CapabilityRead(
                key=str(info.key),
                scope=str(info.scope),
                blocked_when_study_deactivated=info.blocked_when_study_deactivated,
                label=info.label,
                description=info.description,
                roles_providing_it=role_labels_providing(info.key),
            )
            for info in CAPABILITIES.values()
        ],
        roles=[
            RoleRead(
                key=role.key,
                label=role.label,
                description=role.description,
                allowed_scopes=sorted(str(scope) for scope in role.allowed_scopes),
                capabilities=_sorted_keys(role.capabilities()),
                grantable_by_me=grantable_scopes(context.access, role, mode),
            )
            for role in BUILTIN_ROLES
        ],
    )


@fast_api_access_router.get(
    "/user/me/access",
    response_model=MyAccessRead,
    description=(
        "The effective rights of the caller: roles with their source and expiry, and the "
        "resulting capabilities, globally and per visible study. Computed by the same rules "
        "the server enforces."
    ),
    dependencies=[Security(login_only)],
)
async def get_my_access(
    context: AccessContext = Depends(get_access_context),
) -> MyAccessRead:
    access = context.access
    instance_roles = [_assignment_read(assignment) for assignment in access.instance_roles]
    return MyAccessRead(
        user_id=context.user_id,
        mode=str(get_access_management_mode()),
        instance=GlobalAccessRead(
            roles=instance_roles, capabilities=_sorted_keys(access.instance_capabilities)
        ),
        all_studies=GlobalAccessRead(
            roles=[_assignment_read(assignment) for assignment in access.all_studies_roles],
            capabilities=_sorted_keys(access.all_studies_capabilities),
        ),
        studies={
            study_id: _study_access_read(access.study(study_id))
            for study_id in access.visible_study_ids()
        },
        can_use_user_directory=can_use_user_directory(context),
    )


@fast_api_access_router.get(
    "/study/{study_id}/access/me",
    response_model=StudyAccessRead,
    description="The effective rights of the caller on one study. Needs `study.view`.",
)
async def get_my_study_access(
    study_id: uuid.UUID,
    guard: StudyGuard = Security(RequireStudy(Capability.STUDY_VIEW)),
) -> StudyAccessRead:
    return _study_access_read(guard.study_access)
