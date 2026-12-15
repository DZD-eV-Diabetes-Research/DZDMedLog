"""Background task that removes grants whose end has come.

The resolver ignores an expired grant from the moment it expires; this job only cleans up and
writes one `grant_expired` audit event per removed grant. It does not apply the rule about the
last administrator: an admin grant with an end was only accepted while another administrator
without end existed.
"""

import datetime
from typing import Optional

from medlogserver.access.audit import audit_event_without_user, grant_audit_fields
from medlogserver.db._session import get_async_session_context
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.log import get_logger
from medlogserver.model._base_model import get_now_datetime_witout_timezone
from medlogserver.model.access_grant import AuditAction, AuditActorKind
from medlogserver.worker.task import TaskBase

log = get_logger(modulename="Task:GrantExpiry")


async def remove_expired_grants(now: Optional[datetime.datetime] = None) -> int:
    """Delete every grant with `expires_at <= now`. Returns how many were removed."""
    now = now or get_now_datetime_witout_timezone()
    async with get_async_session_context() as session:
        grant_crud = AccessGrantCRUD(session)
        expired = await grant_crud.list_expired_with_holders(now)
        await grant_crud.delete_all_with_audit_events(
            [
                (
                    grant,
                    audit_event_without_user(
                        AuditActorKind.SYSTEM,
                        AuditAction.GRANT_EXPIRED,
                        reason=grant.reason,
                        **grant_audit_fields(
                            grant, holder.user_name, study.key if study is not None else None
                        ),
                    ),
                )
                for grant, holder, study in expired
            ]
        )
    return len(expired)


class TaskRemoveExpiredGrants(TaskBase):
    async def work(self):
        removed = await remove_expired_grants()
        if removed:
            log.info(f"Removed {removed} expired grant(s)")
        return f"Removed {removed} expired grant(s)"
