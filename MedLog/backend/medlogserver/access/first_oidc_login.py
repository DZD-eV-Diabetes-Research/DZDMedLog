"""What the first OpenID Connect login into an existing local account takes away.

The OIDC login finds its account by user name. A local account with a password, which never
logged in through an identity provider and was not created in advance for one, may have been
created by somebody else under the name of a future OIDC user: by a user manager, or through
self-registration. Without this rule, whoever knows its password would get the rights the
identity provider gives that person, and the person would inherit the rights the local account
was given beyond single studies (up to administration).

So at that first login the password logins of the account go, and so do its manual grants of
scope instance and all_studies. The group sync runs right after and gives back what the
identity provider holds for the person. Study grants stay: they reach single studies only and
are what study admins gave the account to work with. Grants of other sources stay as well,
because their own mechanism owns them (configuration, provisioning, the sync of a provider, the
migration's `legacy` grants that the sync reconciles).

Accounts with evidence of OIDC (an earlier OIDC login, or pre-registration for OIDC) are not
touched: their password, if any, was set by an administrator on purpose.

The decision is pure; the callback loads the account state through the CRUDs and stores the
result with `UserAuthCRUD.delete_password_logins_and_grants_with_audit_events`.
"""

from dataclasses import dataclass, field
from typing import Iterable, List, Set
import uuid

from medlogserver.access.accounts import logs_in_through_identity_provider
from medlogserver.access.audit import audit_event_without_user, grant_audit_fields
from medlogserver.access.roles import GrantScope, GrantSource
from medlogserver.model.access_grant import (
    AccessAuditEvent,
    AccessGrant,
    AuditAction,
    AuditActorKind,
)
from medlogserver.model.user import User
from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuth

REASON_FIRST_OIDC_LOGIN_INTO_LOCAL_ACCOUNT = "first_oidc_login_into_local_account"

_SCOPES_BEYOND_SINGLE_STUDIES = (GrantScope.INSTANCE, GrantScope.ALL_STUDIES)


@dataclass(frozen=True)
class LocalAccessToRemove:
    password_logins: List[UserAuth] = field(default_factory=list)
    grants: List[AccessGrant] = field(default_factory=list)

    def removes_anything(self) -> bool:
        return bool(self.password_logins or self.grants)


def plan_first_oidc_login_into_local_account(
    user: User, logins: Iterable[UserAuth], grants: Iterable[AccessGrant]
) -> LocalAccessToRemove:
    """The password logins and grants to remove before the OIDC login of `user` goes on.
    Nothing for accounts without a password login and for accounts with evidence of OIDC."""
    password_logins = [
        login for login in logins if login.auth_source_type == AllowedAuthSchemeType.basic
    ]
    if not password_logins or logs_in_through_identity_provider(user):
        return LocalAccessToRemove()
    return LocalAccessToRemove(
        password_logins=password_logins,
        grants=[
            grant
            for grant in grants
            if grant.source == GrantSource.MANUAL
            and grant.scope in _SCOPES_BEYOND_SINGLE_STUDIES
        ],
    )


def audit_events_of_removed_local_access(
    user: User,
    provider_slug: str,
    removal: LocalAccessToRemove,
    removed_login_ids: Set[uuid.UUID],
    revoked_grant_ids: Set[uuid.UUID],
) -> List[AccessAuditEvent]:
    """One `password_removed` event per password login and one `grant_revoked` event per grant
    that was really removed (a parallel login of the same account may have removed some
    first)."""
    reason_details = {
        "provider": provider_slug,
        "reason": REASON_FIRST_OIDC_LOGIN_INTO_LOCAL_ACCOUNT,
    }
    events = [
        audit_event_without_user(
            AuditActorKind.OIDC_SYNC,
            AuditAction.PASSWORD_REMOVED,
            details={
                "user_name": user.user_name,
                "user_auth_id": str(login.id),
                **reason_details,
            },
            target_user_id=user.id,
        )
        for login in removal.password_logins
        if login.id in removed_login_ids
    ]
    events.extend(
        audit_event_without_user(
            AuditActorKind.OIDC_SYNC,
            AuditAction.GRANT_REVOKED,
            **grant_audit_fields(grant, user.user_name, None, reason_details),
        )
        for grant in removal.grants
        if grant.id in revoked_grant_ids
    )
    return events
