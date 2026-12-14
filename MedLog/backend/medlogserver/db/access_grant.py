"""Database access for grants and the access audit log."""

from typing import List
import uuid

from sqlmodel import select

from medlogserver.db._base_crud import DatabaseInteractionBase
from medlogserver.model.access_grant import AccessAuditEvent, AccessGrant


class AccessGrantCRUD(DatabaseInteractionBase):
    async def list_by_user(self, user_id: uuid.UUID) -> List[AccessGrant]:
        """Every stored grant of the user, expired ones included (the resolver skips them)."""
        query = select(AccessGrant).where(AccessGrant.user_id == user_id)
        return list((await self.session.exec(query)).all())


class AccessAuditEventCRUD(DatabaseInteractionBase):
    async def append(self, event: AccessAuditEvent) -> AccessAuditEvent:
        """Write one event. The log is append only: there is no update or delete."""
        self.session.add(event)
        await self.session.commit()
        await self.session.refresh(event)
        return event
