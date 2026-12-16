"""Rules for granting and revoking roles.

* Nobody grants or widens their own rights, administrators included. Giving up one's own
  grants is allowed, except for the last active administrator and with an API token whose
  scope does not cover the grant (`token_scope.py`).
* A role on one study needs `access.manage` on that study. Any study role may be granted there.
* Instance and all-studies roles need `access.grant_global` (administrators only).
* The target account must exist and be active; the role must exist and fit the scope.
* Grants from an identity provider or the configuration are not revoked through the API.
* The last active administrator can not be revoked, and an expiring administrator grant needs
  another administrator grant without expiry.
* When the identity provider manages rights (`idp` mode), manual grants are refused, except a
  time limited emergency grant by an administrator, with a reason.
* Every change writes one audit event in the same transaction.

The rules are decided here; the queries live in `db/access_grant.py`.
"""

import datetime
from typing import Any, Dict, Optional
import uuid

from fastapi import HTTPException, status

from medlogserver.access import errors
from medlogserver.access.capabilities import Capability
from medlogserver.access.context import AccessContext
from medlogserver.access.errors import DenialReason
from medlogserver.access.guards import InHandlerCheck
from medlogserver.access.mode import AccessManagementMode, get_break_glass_max_days
from medlogserver.access.resolver import EffectiveAccess, as_naive_utc
from medlogserver.access.roles import ROLES, GrantScope, GrantSource, RoleDefinition, RoleKey
from medlogserver.access.token_scope import (
    assert_token_may_give_up_own_grant,
    raise_if_token_scope_withholds_global_capability,
    token_scope_refusal_of_giving_up_own_grant,
)
from medlogserver.db.access_grant import AccessGrantCRUD, GrantVisibility
from medlogserver.db.study import StudyCRUD
from medlogserver.db.user import UserCRUD
from medlogserver.access.audit import audit_event_by_user, grant_audit_fields
from medlogserver.model.access_grant import AccessAuditEvent, AccessGrant, AuditAction
from medlogserver.model.api_only.access import AccessGrantCreate
from medlogserver.model.user import User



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


# ── who sees which grants ─────────────────────────────────────────────────────


def grant_visibility(access: EffectiveAccess, user_id: uuid.UUID) -> Optional[GrantVisibility]:
    """`None` means every grant (`user.read`). Otherwise: the own grants, the grants on studies
    where the caller manages access, and, for anyone who manages access somewhere, the grants
    on all studies (they give access to those studies too)."""
    if access.has_global(Capability.USER_READ):
        return None
    managed_study_ids = frozenset(
        study_id
        for study_id, study_access in access.studies.items()
        if Capability.ACCESS_MANAGE in study_access.capabilities
    )
    return GrantVisibility(
        own_user_id=user_id,
        managed_study_ids=managed_study_ids,
        includes_all_studies_grants=access.has_any_study(Capability.ACCESS_MANAGE),
    )


def is_grant_visible(visibility: Optional[GrantVisibility], grant: AccessGrant) -> bool:
    if visibility is None:
        return True
    if str(grant.user_id) == str(visibility.own_user_id):
        return True
    if grant.scope == GrantScope.ALL_STUDIES:
        return visibility.includes_all_studies_grants
    return grant.study_id is not None and grant.study_id in visibility.managed_study_ids


def _may_revoke_grant_of_someone_else(access: EffectiveAccess, grant: AccessGrant) -> bool:
    if grant.scope == GrantScope.STUDY:
        return access.has_study(Capability.ACCESS_MANAGE, grant.study_id)
    return access.has_global(Capability.ACCESS_GRANT_GLOBAL)


def revocation_refusal(context: AccessContext, grant: AccessGrant) -> Optional[DenialReason]:
    """Why the caller can not revoke the grant, or `None`, by the rules of `revoke_grant`.
    The last active administrator is only checked when revoking (it needs the database)."""
    if GrantSource.is_oidc(grant.source):
        return DenialReason.MANAGED_BY_IDP
    if grant.source == GrantSource.CONFIG:
        return DenialReason.MANAGED_BY_CONFIG
    if str(grant.user_id) == str(context.user_id):
        token_refusal = token_scope_refusal_of_giving_up_own_grant(
            context, grant.scope, grant.study_id
        )
        return token_refusal.reason if token_refusal is not None else None
    if _may_revoke_grant_of_someone_else(context.access, grant):
        return None
    owner_access = context.access_without_token_scope
    if owner_access is not None and _may_revoke_grant_of_someone_else(owner_access, grant):
        return DenialReason.TOKEN_SCOPE
    return DenialReason.MISSING_CAPABILITY


# ── refusals ──────────────────────────────────────────────────────────────────


def _invalid(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _assert_role_fits_scope(request: AccessGrantCreate) -> GrantScope:
    role = ROLES.get(request.role)
    if role is None:
        raise _invalid(f"Die Rolle „{request.role}“ gibt es nicht.")
    try:
        scope = GrantScope(request.scope)
    except ValueError:
        raise _invalid(f"Den Geltungsbereich „{request.scope}“ gibt es nicht.")
    if scope not in role.allowed_scopes:
        raise _invalid(
            f"Die Rolle „{role.label}“ kann nicht mit dem Geltungsbereich „{scope}“ vergeben "
            "werden."
        )
    if (scope == GrantScope.STUDY) != (request.study_id is not None):
        raise _invalid(
            "Eine Studie wird genau dann angegeben, wenn der Geltungsbereich „study“ ist."
        )
    return scope


def _assert_may_grant(check: InHandlerCheck, scope: GrantScope, study_id) -> None:
    if scope == GrantScope.STUDY:
        check.require_study(Capability.ACCESS_MANAGE, study_id)
    else:
        check.require_global(Capability.ACCESS_GRANT_GLOBAL)


def _assert_emergency_grant_if_idp_mode(
    check: InHandlerCheck,
    request: AccessGrantCreate,
    mode: AccessManagementMode,
    now: datetime.datetime,
) -> bool:
    """In `idp` mode a manual grant is an emergency grant: administrators only, with a reason
    and an end at most `ACCESS_BREAK_GLASS_MAX_DAYS` ahead. Returns whether it is one."""
    if mode != AccessManagementMode.IDP:
        return False
    if not check.has_global(Capability.ACCESS_GRANT_GLOBAL):
        # An administrator whose API token withholds the right must hear that the token is
        # the reason, not that only administrators may do this.
        raise_if_token_scope_withholds_global_capability(
            check.context, Capability.ACCESS_GRANT_GLOBAL
        )
        raise errors.managed_by_identity_provider(
            "Rechte werden auf dieser Instanz über den Identity Provider verwaltet. Einen "
            "Notfallzugang kann nur die Administration vergeben."
        )
    max_days = get_break_glass_max_days()
    latest_end = now + datetime.timedelta(days=max_days)
    expires_at = as_naive_utc(request.expires_at)
    if not (request.reason or "").strip() or expires_at is None or expires_at > latest_end:
        raise errors.managed_by_identity_provider(
            "Rechte werden auf dieser Instanz über den Identity Provider verwaltet. Ein "
            "Notfallzugang braucht eine Begründung und ein Ablaufdatum in höchstens "
            f"{max_days} Tagen."
        )
    return True


def assert_expiry_fits_source(
    source: str, expires_at: Optional[datetime.datetime], now: datetime.datetime
) -> None:
    """Only manual grants (emergency grants included) expire. Grants of the identity
    provider, the configuration or provisioning follow their source instead."""
    if expires_at is None:
        return
    if source != GrantSource.MANUAL:
        raise _invalid("Nur manuell vergebene Rechte können ein Ablaufdatum haben.")
    if as_naive_utc(expires_at) <= now:
        raise _invalid("Das Ablaufdatum liegt in der Vergangenheit.")


async def _load_active_target(user_crud: UserCRUD, user_id: uuid.UUID) -> User:
    target = await user_crud.get(user_id, show_deactivated=True)
    if target is None or target.deactivated:
        raise _invalid("Diesen Benutzer gibt es nicht, oder das Konto ist deaktiviert.")
    return target


async def permanent_admin_ids(
    grant_crud: AccessGrantCRUD,
    now: datetime.datetime,
    excluding_grant_id: Optional[uuid.UUID] = None,
    excluding_user_id: Optional[uuid.UUID] = None,
) -> set:
    """Active accounts that stay administrators for good: an admin grant without expiry.
    Expiring admin grants do not count: they end without anybody acting."""
    admin_ids = await grant_crud.list_ids_of_active_users_holding(
        RoleKey.ADMIN,
        GrantScope.INSTANCE,
        now,
        only_without_expiry=True,
        excluding_grant_id=excluding_grant_id,
    )
    if excluding_user_id is not None:
        admin_ids.discard(uuid.UUID(str(excluding_user_id)))
    return admin_ids


async def lock_admin_grants(grant_crud: AccessGrantCRUD) -> None:
    """Call before counting administrators for a change that can take one away, in the
    transaction that stores the change. Two admins who revoke or deactivate each other at the
    same moment would otherwise each still see the other and both pass. The lock holds until
    that transaction ends."""
    await grant_crud.lock_grants_of_role_until_commit(RoleKey.ADMIN, GrantScope.INSTANCE)


async def revoking_admin_grant_leaves_no_admin(
    grant_crud: AccessGrantCRUD, grant: AccessGrant, now: datetime.datetime
) -> bool:
    """Whether revoking the admin grant takes away the last administrator. Administrators
    without end count first; an admin grant with an end only matters when there are none, and
    then only as the last admin grant of any kind. Call after `lock_admin_grants`."""
    if await permanent_admin_ids(grant_crud, now, excluding_grant_id=grant.id):
        return False
    if grant.expires_at is None:
        return True
    other_admin_ids = await grant_crud.list_ids_of_active_users_holding(
        RoleKey.ADMIN, GrantScope.INSTANCE, now, excluding_grant_id=grant.id
    )
    return not other_admin_ids


def _last_admin_refusal(detail: str) -> errors.AccessDenied:
    return errors.last_admin(
        f"{detail} Sonst gäbe es keine aktive Administration mehr. Vorher muss eine andere "
        "Person die Rolle Administration bekommen."
    )


# ── audit ─────────────────────────────────────────────────────────────────────


async def _study_key(study_crud: StudyCRUD, study_id) -> Optional[str]:
    if study_id is None:
        return None
    study = await study_crud.get(study_id, show_deactivated=True)
    return study.key if study is not None else None


async def _grant_audit_event(
    context: AccessContext,
    action: str,
    grant: AccessGrant,
    target: User,
    study_crud: StudyCRUD,
    reason: Optional[str],
    extra_details: Optional[Dict[str, Any]] = None,
) -> AccessAuditEvent:
    return audit_event_by_user(
        context,
        action,
        reason=reason,
        **grant_audit_fields(
            grant,
            target.user_name,
            await _study_key(study_crud, grant.study_id),
            extra_details,
        ),
    )


# ── grant and revoke ──────────────────────────────────────────────────────────


async def create_manual_grant(
    check: InHandlerCheck,
    request: AccessGrantCreate,
    *,
    grant_crud: AccessGrantCRUD,
    user_crud: UserCRUD,
    study_crud: StudyCRUD,
    mode: AccessManagementMode,
    now: datetime.datetime,
) -> AccessGrant:
    context = check.context
    scope = _assert_role_fits_scope(request)
    _assert_may_grant(check, scope, request.study_id)
    is_emergency_grant = _assert_emergency_grant_if_idp_mode(check, request, mode, now)
    if str(request.user_id) == str(context.user_id):
        raise errors.self_action(
            "Eigene Rechte kann niemand selbst vergeben oder erweitern. Das muss eine andere "
            "Person mit diesem Recht tun."
        )
    target = await _load_active_target(user_crud, request.user_id)
    expires_at = as_naive_utc(request.expires_at)
    assert_expiry_fits_source(GrantSource.MANUAL, expires_at, now)
    if request.role == RoleKey.ADMIN and expires_at is not None:
        if not await permanent_admin_ids(grant_crud, now):
            raise _last_admin_refusal(
                "Die Rolle Administration kann nur mit Ablaufdatum vergeben werden, wenn eine "
                "andere aktive Administration ohne Ablaufdatum besteht."
            )
    same_grant = await grant_crud.find_same_grant(
        target.id, request.role, scope, request.study_id, GrantSource.MANUAL
    )
    if same_grant is not None and (
        same_grant.expires_at is None or as_naive_utc(same_grant.expires_at) > now
    ):
        raise _already_granted()
    grant = AccessGrant(
        user_id=target.id,
        role=request.role,
        scope=scope,
        study_id=request.study_id,
        source=GrantSource.MANUAL,
        expires_at=expires_at,
        granted_by_user_id=context.user_id,
        granted_at=now,
        reason=request.reason,
    )
    extra_details = {}
    if is_emergency_grant:
        extra_details["break_glass"] = True
    if same_grant is not None:
        extra_details["replaced_expired_grant_id"] = str(same_grant.id)
    event = await _grant_audit_event(
        context,
        AuditAction.GRANT_CREATED,
        grant,
        target,
        study_crud,
        request.reason,
        extra_details,
    )
    return await grant_crud.create_with_audit_event(
        grant, event, replacing=same_grant, exception_if_taken=_already_granted()
    )


def _already_granted() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Dieses Recht ist bereits manuell vergeben.",
    )


def _assert_revocable_source(grant: AccessGrant) -> None:
    if GrantSource.is_oidc(grant.source):
        raise errors.managed_by_identity_provider(
            "Dieses Recht wird über den Identity Provider verwaltet und kann hier nicht "
            "entzogen werden. Ein zusätzliches manuelles Recht bleibt möglich."
        )
    if grant.source == GrantSource.CONFIG:
        raise errors.managed_by_configuration(
            "Dieses Recht wird über die Konfiguration verwaltet und kann hier nicht entzogen "
            "werden."
        )


def _assert_may_revoke_grant_of_someone_else(check: InHandlerCheck, grant: AccessGrant) -> None:
    if grant.scope == GrantScope.STUDY:
        check.require_study(Capability.ACCESS_MANAGE, grant.study_id)
    else:
        check.require_global(Capability.ACCESS_GRANT_GLOBAL)


def _is_hidden_only_by_token_scope(context: AccessContext, grant: AccessGrant) -> bool:
    owner_access = context.access_without_token_scope
    return owner_access is not None and is_grant_visible(
        grant_visibility(owner_access, context.user_id), grant
    )


async def revoke_grant(
    check: InHandlerCheck,
    grant_id: uuid.UUID,
    reason: Optional[str],
    *,
    grant_crud: AccessGrantCRUD,
    user_crud: UserCRUD,
    study_crud: StudyCRUD,
    now: datetime.datetime,
) -> None:
    context = check.context
    grant = await grant_crud.get(grant_id)
    if grant is None or not is_grant_visible(
        grant_visibility(context.access, context.user_id), grant
    ):
        if grant is not None and _is_hidden_only_by_token_scope(context, grant):
            # The owner of the API token sees the grant: the capability check names the
            # token as the reason, instead of claiming the grant does not exist.
            _assert_may_revoke_grant_of_someone_else(check, grant)
        # the same answer for a missing grant and one the caller may not see
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Dieses Recht gibt es nicht (mehr)."
        )
    _assert_revocable_source(grant)
    if str(grant.user_id) == str(context.user_id):
        # Giving up one's own rights needs no capability, but an API token may still be
        # limited to reading or to other studies.
        assert_token_may_give_up_own_grant(context, grant.scope, grant.study_id)
        check.mark_checked()
    else:
        _assert_may_revoke_grant_of_someone_else(check, grant)
    target = await user_crud.get(grant.user_id, show_deactivated=True)
    if grant.role == RoleKey.ADMIN and not target.deactivated:
        await lock_admin_grants(grant_crud)
        if await revoking_admin_grant_leaves_no_admin(grant_crud, grant, now):
            raise _last_admin_refusal("Diese Rolle Administration kann nicht entzogen werden.")
    event = await _grant_audit_event(
        context, AuditAction.GRANT_REVOKED, grant, target, study_crud, reason
    )
    await grant_crud.delete_with_audit_event(grant, event)
