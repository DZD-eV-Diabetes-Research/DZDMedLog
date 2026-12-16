"""The access API: what exists, who may do what, and why."""

import csv
import datetime
import io
import json
from typing import Iterable, List, Literal, Optional, Type
import uuid

from fastapi import APIRouter, Depends, Query, Response, Security, status

from medlogserver.access.accounts import may_use_user_directory
from medlogserver.access.audit import assert_may_read_audit_log
from medlogserver.access.capabilities import CAPABILITIES, Capability
from medlogserver.access.context import AccessContext, get_access_context
from medlogserver.access.errors import role_labels_providing
from medlogserver.access.grants import (
    create_manual_grant,
    grant_visibility,
    grantable_scopes,
    revocation_refusal,
    revoke_grant,
)
from medlogserver.access.guards import (
    InHandlerCheck,
    RequireStudy,
    StudyGuard,
    in_handler,
    login_only,
)
from medlogserver.access.mode import get_access_management_mode
from medlogserver.access.resolver import (
    OPEN_ACCESS_ROLES,
    RoleAssignment,
    StudyAccess,
    as_naive_utc,
)
from medlogserver.access.roles import BUILTIN_ROLES, ROLES, GrantScope, GrantSource
from medlogserver.api.access_refusal_docs import (
    access_denied_or_plain_error_response,
    access_denied_response,
)
from medlogserver.api.paginator import (
    PaginatedResponse,
    QueryParamsInterface,
    create_query_params_class,
    page_of_assembled_list,
)
from medlogserver.db.access_grant import (
    AccessAuditEventCRUD,
    AccessGrantCRUD,
    AuditEventFilter,
    GrantListFilter,
)
from medlogserver.db.study import StudyCRUD
from medlogserver.db.user import UserCRUD
from medlogserver.model._base_model import get_now_datetime_witout_timezone
from medlogserver.model.access_grant import AccessAuditEvent, AccessGrant
from medlogserver.model.api_only.access import (
    AccessCatalogRead,
    AccessGrantCreate,
    AccessGrantRead,
    CapabilityRead,
    DenialReason,
    GlobalAccessRead,
    MyAccessRead,
    RoleAssignmentRead,
    RoleRead,
    StudyAccessEntryRead,
    StudyAccessRead,
    UserDirectoryEntry,
)
from medlogserver.model.user import User

OPEN_STUDY_HOLDER_LABEL = "Alle angemeldeten Benutzer (offene Studie)"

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
        can_use_user_directory=may_use_user_directory(context.access),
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


# ── grants ────────────────────────────────────────────────────────────────────


def _grant_read(
    context: AccessContext, grant: AccessGrant, user: User, now: datetime.datetime
) -> AccessGrantRead:
    not_revocable_reason = revocation_refusal(context, grant)
    return AccessGrantRead(
        id=grant.id,
        user_id=grant.user_id,
        user=UserDirectoryEntry.from_user(user),
        role=grant.role,
        role_label=ROLES[grant.role].label if grant.role in ROLES else grant.role,
        scope=grant.scope,
        study_id=grant.study_id,
        study_name=context.study_name(grant.study_id) if grant.study_id else None,
        source=grant.source,
        expires_at=grant.expires_at,
        is_expired=grant.expires_at is not None and grant.expires_at <= now,
        granted_by_user_id=grant.granted_by_user_id,
        granted_at=grant.granted_at,
        reason=grant.reason,
        revocable_by_me=not_revocable_reason is None,
        not_revocable_reason=not_revocable_reason,
    )


# Only the stored columns of a grant can be sorted by in the query; the user, the labels and
# what the caller may revoke are filled in per row afterwards.
AccessGrantQueryParams: Type[QueryParamsInterface] = create_query_params_class(
    AccessGrantRead,
    non_sortable_attributes=[
        "user",
        "role_label",
        "study_name",
        "is_expired",
        "revocable_by_me",
        "not_revocable_reason",
    ],
)


@fast_api_access_router.get(
    "/access/grants",
    response_model=PaginatedResponse[AccessGrantRead],
    description=(
        "Stored grants the caller may see: with `user.read` all of them; with `access.manage` "
        "the grants on those studies and the grants on all studies; everyone their own. "
        "Expired grants only with `include_expired`. Sorted by user name, role and grant time "
        "unless `order_by` names a stored field of the grant."
    ),
)
async def list_grants(
    user_id: Optional[uuid.UUID] = Query(default=None),
    study_id: Optional[uuid.UUID] = Query(default=None),
    scope: Optional[GrantScope] = Query(default=None),
    source: Optional[str] = Query(default=None),
    include_expired: bool = Query(default=False),
    pagination: QueryParamsInterface = Depends(AccessGrantQueryParams),
    check: InHandlerCheck = Security(in_handler([Capability.USER_READ, Capability.ACCESS_MANAGE])),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
) -> PaginatedResponse[AccessGrantRead]:
    context = check.context
    # Every logged in user may call this; the capabilities only widen what is listed.
    check.mark_checked()
    now = get_now_datetime_witout_timezone()
    grant_filter = GrantListFilter(
        now=now,
        user_id=user_id,
        study_id=study_id,
        scope=scope,
        source=source,
        include_expired=include_expired,
        visibility=grant_visibility(context.access, context.user_id),
    )
    rows = await grant_crud.list_with_users(grant_filter, pagination)
    return PaginatedResponse(
        total_count=await grant_crud.count_with_users(grant_filter),
        offset=pagination.offset,
        count=len(rows),
        items=[_grant_read(context, grant, user, now) for grant, user in rows],
    )


@fast_api_access_router.post(
    "/access/grants",
    response_model=AccessGrantRead,
    status_code=status.HTTP_201_CREATED,
    description=(
        "Grant a role. A role on one study needs `access.manage` on that study; roles on all "
        "studies or on the instance need `access.grant_global`. Nobody grants rights to "
        "themselves. When the identity provider manages rights, only administrators grant, "
        "as an emergency grant with reason and expiry."
    ),
    responses={
        status.HTTP_409_CONFLICT: access_denied_or_plain_error_response(
            "The identity provider manages rights and this is no valid emergency grant (reason "
            "`managed_by_idp`), an expiring administrator grant would leave no permanent "
            "administrator (`last_admin`), or the same role is already granted manually (only "
            "`detail`)."
        ),
    },
)
async def create_grant(
    request: AccessGrantCreate,
    check: InHandlerCheck = Security(
        in_handler([Capability.ACCESS_MANAGE, Capability.ACCESS_GRANT_GLOBAL])
    ),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
) -> AccessGrantRead:
    now = get_now_datetime_witout_timezone()
    grant = await create_manual_grant(
        check,
        request,
        grant_crud=grant_crud,
        user_crud=user_crud,
        study_crud=study_crud,
        mode=get_access_management_mode(),
        now=now,
    )
    user = await user_crud.get(grant.user_id, show_deactivated=True)
    return _grant_read(check.context, grant, user, now)


@fast_api_access_router.delete(
    "/access/grants/{grant_id}",
    response_class=Response,
    status_code=status.HTTP_204_NO_CONTENT,
    description=(
        "Revoke a grant. Needs the right that grants it; own grants can be given up, except "
        "by the last administrator and with an API token whose scope does not cover the "
        "grant (403 `token_scope`). Grants of the identity provider or the configuration are "
        "not revoked here (409)."
    ),
    responses={
        status.HTTP_409_CONFLICT: access_denied_response(
            "The grant comes from the identity provider (reason `managed_by_idp`) or the "
            "configuration (`managed_by_config`), or it is the last administrator grant "
            "(`last_admin`)."
        ),
    },
)
async def delete_grant(
    grant_id: uuid.UUID,
    reason: Optional[str] = Query(default=None, max_length=1024),
    check: InHandlerCheck = Security(
        in_handler([Capability.ACCESS_MANAGE, Capability.ACCESS_GRANT_GLOBAL])
    ),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
) -> Response:
    await revoke_grant(
        check,
        grant_id,
        reason,
        grant_crud=grant_crud,
        user_crud=user_crud,
        study_crud=study_crud,
        now=get_now_datetime_witout_timezone(),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# The rows are put together in Python, so every field but the nested user can be sorted by.
StudyAccessEntryQueryParams: Type[QueryParamsInterface] = create_query_params_class(
    StudyAccessEntryRead, non_sortable_attributes=["user"]
)


@fast_api_access_router.get(
    "/study/{study_id}/access",
    response_model=PaginatedResponse[StudyAccessEntryRead],
    description=(
        "Everyone with access to the study: grants on the study, on all studies and instance "
        "roles that reach every study, and for an open study the rows for every logged in "
        "user. Each row says whether the caller may revoke it. Sorted by user name and role "
        "with the rows of an open study last, unless `order_by` says otherwise. "
        "Needs `access.manage`."
    ),
)
async def list_study_access(
    study_id: uuid.UUID,
    pagination: QueryParamsInterface = Depends(StudyAccessEntryQueryParams),
    guard: StudyGuard = Security(RequireStudy(Capability.ACCESS_MANAGE)),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
) -> PaginatedResponse[StudyAccessEntryRead]:
    context = guard.context
    entries = []
    for grant, user in await grant_crud.list_reaching_study_with_users(
        study_id, get_now_datetime_witout_timezone()
    ):
        role = ROLES.get(grant.role)
        if role is None or not role.study_capabilities:
            continue
        not_revocable_reason = revocation_refusal(context, grant)
        entries.append(
            StudyAccessEntryRead(
                user=UserDirectoryEntry.from_user(user),
                holder_label=user.display_name or user.user_name,
                role=grant.role,
                role_label=role.label,
                scope=grant.scope,
                source=grant.source,
                grant_id=grant.id,
                expires_at=grant.expires_at,
                revocable_by_me=not_revocable_reason is None,
                not_revocable_reason=not_revocable_reason,
            )
        )
    if guard.study_access.no_permissions:
        entries.extend(
            StudyAccessEntryRead(
                user=None,
                holder_label=OPEN_STUDY_HOLDER_LABEL,
                role=role_key,
                role_label=ROLES[role_key].label,
                scope=GrantScope.STUDY,
                source=GrantSource.OPEN_ACCESS,
                revocable_by_me=False,
                not_revocable_reason=DenialReason.OPEN_ACCESS,
            )
            for role_key in OPEN_ACCESS_ROLES
        )
    # Grants, roles that reach every study and the rows of an open study come from different
    # sources, and a study has few enough of them to sort and page the whole list here.
    return page_of_assembled_list(entries, pagination)


AUDIT_CSV_COLUMNS = [
    "id",
    "at",
    "actor_user_id",
    "actor_token_id",
    "actor_kind",
    "action",
    "target_user_id",
    "study_id",
    "role",
    "scope",
    "source",
    "reason",
    "details",
]
# Spreadsheet programs run a cell that starts with one of these as a formula.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = value.isoformat() if isinstance(value, datetime.datetime) else str(value)
    return f"'{text}" if text.startswith(_FORMULA_START) else text


def _audit_events_as_csv(events: List[AccessAuditEvent]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(AUDIT_CSV_COLUMNS)
    for event in events:
        writer.writerow([_csv_cell(getattr(event, column)) for column in AUDIT_CSV_COLUMNS])
    return output.getvalue()


# `details` can not be sorted by: a JSON column has no order in PostgreSQL.
AuditEventQueryParams: Type[QueryParamsInterface] = create_query_params_class(
    AccessAuditEvent,
    default_order_by_attr="at",
    default_order_desc=True,
    non_sortable_attributes=["details"],
)


@fast_api_access_router.get(
    "/access/audit",
    response_model=PaginatedResponse[AccessAuditEvent],
    description=(
        "The audit log of rights and account changes, exports and study settings, newest first "
        "unless `order_by` and `order_desc` say otherwise (`order_desc` is true by default). "
        "`user_id` matches the acting and the affected account; `since` is inclusive. "
        "`format=csv` downloads every matching event newest first (offset, limit and the "
        "ordering parameters do not apply). "
        "Needs `audit.read`, or `access.manage` on the study given as `study_id`."
    ),
    responses={200: {"content": {"text/csv": {}}}},
)
async def list_audit_events(
    study_id: Optional[uuid.UUID] = Query(default=None),
    user_id: Optional[uuid.UUID] = Query(default=None),
    action: Optional[str] = Query(default=None, max_length=64, pattern=r"^[a-z_]+$"),
    since: Optional[datetime.datetime] = Query(default=None),
    format: Literal["json", "csv"] = Query(default="json"),
    pagination: QueryParamsInterface = Depends(AuditEventQueryParams),
    check: InHandlerCheck = Security(in_handler([Capability.AUDIT_READ, Capability.ACCESS_MANAGE])),
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
):
    assert_may_read_audit_log(check, study_id)
    event_filter = AuditEventFilter(
        study_id=study_id,
        user_id=user_id,
        action=action,
        since=as_naive_utc(since),
    )
    if format == "csv":
        events = await audit_crud.list_filtered(event_filter)
        return Response(
            content=_audit_events_as_csv(events),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="medlog_audit.csv"'},
        )
    events = await audit_crud.list_filtered(event_filter, pagination)
    return PaginatedResponse(
        total_count=await audit_crud.count_filtered(event_filter),
        offset=pagination.offset,
        count=len(events),
        items=events,
    )
