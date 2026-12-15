"""Audit events of actions done through the API.

Every change of rights or accounts writes one `access_audit_event` in the same transaction as
the change itself (see `AccessAuditEventCRUD.add_to_transaction`). Names of users and studies
are copied into `details`, so the log stays readable after they are deleted.
"""

from typing import Any, Dict, Optional

from medlogserver.access.context import AccessContext
from medlogserver.model.access_grant import AccessAuditEvent, AuditActorKind
from medlogserver.model.user import User


def audit_event_by_user(
    context: AccessContext, action: str, details: Optional[Dict[str, Any]] = None, **fields
) -> AccessAuditEvent:
    """An audit event of an action the caller of the request did."""
    return AccessAuditEvent(
        actor_user_id=context.user_id,
        actor_token_id=context.token_auth_id,
        actor_kind=AuditActorKind.USER,
        action=action,
        details=details,
        **fields,
    )


def account_audit_event(
    context: AccessContext,
    action: str,
    target: User,
    details: Optional[Dict[str, Any]] = None,
) -> AccessAuditEvent:
    """An audit event of a change to the account `target`."""
    return audit_event_by_user(
        context,
        action,
        details={"user_name": target.user_name, **(details or {})},
        target_user_id=target.id,
    )
