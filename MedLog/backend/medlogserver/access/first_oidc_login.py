"""What the first OpenID Connect login into an existing local account takes away.

The OIDC login finds its account by user name. A local account with a password, which never
logged in through an identity provider and was not created in advance for one, may have been
created by somebody else under the name of a future OIDC user: by a user manager, or through
self-registration. Without this rule, whoever knows its password would get the rights the
identity provider gives that person, and the person would inherit the rights the local account
was given beyond single studies (up to administration).

So at that first login the password logins of the account go, and so do its managed API tokens
(whoever knows the password may have created them) and its manual grants of scope instance and
all_studies. The group sync runs right after and gives back what the identity provider holds
for the person. Study grants stay: they reach single studies only and are what study admins
gave the account to work with. Grants of other sources stay as well, because their own
mechanism owns them (configuration, provisioning, the sync of a provider, the migration's
`legacy` grants that the sync reconciles).

The last-admin rule stays in force: a manual admin grant whose removal would leave the
instance without an active administrator is kept, with a warning in the log. Otherwise the
first OIDC login of the last local administrator would lock everybody out of administration
until somebody uses the break-glass command line.

Accounts with evidence of OIDC (an earlier OIDC login, an OIDC login stored for the account, or
pre-registration for OIDC) are not touched: their password, if any, was set by an
administrator on purpose. The stored OIDC login matters for accounts that logged in through
OIDC before `last_oidc_login_at` existed and were not backfilled.

The plan is pure; `keep_grant_of_last_admin` counts administrators through the CRUD, and the
callback stores the result with
`UserAuthCRUD.delete_password_logins_managed_tokens_and_grants_with_audit_events`.
"""

import dataclasses
from dataclasses import dataclass, field
import datetime
from typing import Iterable, List, Set
import uuid

from medlogserver.access.accounts import logs_in_through_identity_provider
from medlogserver.access.audit import audit_event_without_user, grant_audit_fields
from medlogserver.access.grants import lock_admin_grants, revoking_admin_grant_leaves_no_admin
from medlogserver.access.resolver import as_naive_utc
from medlogserver.access.roles import GrantScope, GrantSource, RoleKey
from medlogserver.db.access_grant import AccessGrantCRUD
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
    managed_api_tokens: List[UserAuth] = field(default_factory=list)
    grants: List[AccessGrant] = field(default_factory=list)
    # Manual admin grants that stay because removing them would leave no administrator.
    kept_admin_grants: List[AccessGrant] = field(default_factory=list)

    def removes_anything(self) -> bool:
        return bool(self.password_logins or self.managed_api_tokens or self.grants)


def _has_evidence_of_oidc(user: User, logins: Iterable[UserAuth]) -> bool:
    return logs_in_through_identity_provider(user) or any(
        login.auth_source_type == AllowedAuthSchemeType.oidc for login in logins
    )


def plan_first_oidc_login_into_local_account(
    user: User, logins: Iterable[UserAuth], grants: Iterable[AccessGrant]
) -> LocalAccessToRemove:
    """The password logins, managed API tokens and grants to remove before the OIDC login of
    `user` goes on. `logins` are all stored logins of the account, of every kind. Nothing for
    accounts without a password login and for accounts with evidence of OIDC."""
    logins = list(logins)
    password_logins = [
        login for login in logins if login.auth_source_type == AllowedAuthSchemeType.basic
    ]
    if not password_logins or _has_evidence_of_oidc(user, logins):
        return LocalAccessToRemove()
    return LocalAccessToRemove(
        password_logins=password_logins,
        managed_api_tokens=[login for login in logins if login.is_managed_api_token],
        grants=[
            grant
            for grant in grants
            if grant.source == GrantSource.MANUAL
            and grant.scope in _SCOPES_BEYOND_SINGLE_STUDIES
        ],
    )


def _is_unexpired_admin_grant(grant: AccessGrant, now: datetime.datetime) -> bool:
    return (
        grant.role == RoleKey.ADMIN
        and grant.scope == GrantScope.INSTANCE
        and (grant.expires_at is None or as_naive_utc(grant.expires_at) > now)
    )


async def keep_grant_of_last_admin(
    removal: LocalAccessToRemove, grant_crud: AccessGrantCRUD, now: datetime.datetime
) -> LocalAccessToRemove:
    """`removal` without the admin grants whose removal would leave no active administrator
    (the rule `revoke_grant` applies). Takes the admin lock when there is an admin grant to
    check, so the removal must be stored in the same transaction, in the session of
    `grant_crud`."""
    admin_grants = [grant for grant in removal.grants if _is_unexpired_admin_grant(grant, now)]
    if not admin_grants:
        return removal
    await lock_admin_grants(grant_crud)
    kept_admin_grants = [
        grant
        for grant in admin_grants
        if await revoking_admin_grant_leaves_no_admin(grant_crud, grant, now)
    ]
    if not kept_admin_grants:
        return removal
    kept_ids = {grant.id for grant in kept_admin_grants}
    return dataclasses.replace(
        removal,
        grants=[grant for grant in removal.grants if grant.id not in kept_ids],
        kept_admin_grants=kept_admin_grants,
    )


def audit_events_of_removed_local_access(
    user: User,
    provider_slug: str,
    removal: LocalAccessToRemove,
    removed_login_ids: Set[uuid.UUID],
    revoked_token_ids: Set[uuid.UUID],
    revoked_grant_ids: Set[uuid.UUID],
) -> List[AccessAuditEvent]:
    """One `password_removed` event per password login, one `token_revoked` event per managed
    API token and one `grant_revoked` event per grant that was really removed (a parallel
    login of the same account may have removed some first)."""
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
            AuditAction.TOKEN_REVOKED,
            details={
                "user_name": user.user_name,
                "token_id": str(token.id),
                "name": token.api_token_name,
                **reason_details,
            },
            target_user_id=user.id,
        )
        for token in removal.managed_api_tokens
        if token.id in revoked_token_ids
    )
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
