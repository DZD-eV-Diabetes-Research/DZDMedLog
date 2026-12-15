"""Database access for grants and the access audit log."""

from dataclasses import dataclass
import datetime
from typing import FrozenSet, List, Optional, Set, Tuple
import uuid

from sqlalchemy.exc import IntegrityError
from sqlmodel import func, or_, select

from medlogserver.db._base_crud import DatabaseInteractionBase
from medlogserver.model.access_grant import AccessAuditEvent, AccessGrant, AuditAction
from medlogserver.model.study import Study
from medlogserver.model.user import User

SCOPE_INSTANCE = "instance"
SCOPE_STUDY = "study"
SCOPE_ALL_STUDIES = "all_studies"


@dataclass(frozen=True)
class GrantVisibility:
    """The grants a caller may see when it can not see all of them: its own grants, the grants
    on studies where it manages access, and, if set, grants on all studies."""

    own_user_id: uuid.UUID
    managed_study_ids: FrozenSet[uuid.UUID]
    includes_all_studies_grants: bool


def _is_unexpired(now: datetime.datetime):
    return or_(AccessGrant.expires_at == None, AccessGrant.expires_at > now)  # noqa: E711


class AccessGrantCRUD(DatabaseInteractionBase):
    async def list_by_user(self, user_id: uuid.UUID) -> List[AccessGrant]:
        """Every stored grant of the user, expired ones included (the resolver skips them)."""
        query = select(AccessGrant).where(AccessGrant.user_id == user_id)
        return list((await self.session.exec(query)).all())

    async def get(self, grant_id: uuid.UUID) -> Optional[AccessGrant]:
        return await self.session.get(AccessGrant, grant_id)

    async def find_same_grant(
        self,
        user_id: uuid.UUID,
        role: str,
        scope: str,
        study_id: Optional[uuid.UUID],
        source: str,
    ) -> Optional[AccessGrant]:
        """The stored grant with the same user, role, scope, study and source, if any. There is
        at most one (unique indexes)."""
        query = select(AccessGrant).where(
            AccessGrant.user_id == user_id,
            AccessGrant.role == role,
            AccessGrant.scope == scope,
            AccessGrant.source == source,
        )
        if study_id is None:
            query = query.where(AccessGrant.study_id == None)  # noqa: E711
        else:
            query = query.where(AccessGrant.study_id == study_id)
        return (await self.session.exec(query)).first()

    async def list_with_users(
        self,
        now: datetime.datetime,
        user_id: Optional[uuid.UUID] = None,
        study_id: Optional[uuid.UUID] = None,
        scope: Optional[str] = None,
        source: Optional[str] = None,
        include_expired: bool = False,
        visibility: Optional[GrantVisibility] = None,
    ) -> List[Tuple[AccessGrant, User]]:
        """Grants with their user, filtered. `visibility=None` means every grant."""
        query = select(AccessGrant, User).join(User, User.id == AccessGrant.user_id)
        if user_id is not None:
            query = query.where(AccessGrant.user_id == user_id)
        if study_id is not None:
            query = query.where(AccessGrant.study_id == study_id)
        if scope is not None:
            query = query.where(AccessGrant.scope == scope)
        if source is not None:
            query = query.where(AccessGrant.source == source)
        if not include_expired:
            query = query.where(_is_unexpired(now))
        if visibility is not None:
            visible = [AccessGrant.user_id == visibility.own_user_id]
            if visibility.managed_study_ids:
                visible.append(AccessGrant.study_id.in_(visibility.managed_study_ids))
            if visibility.includes_all_studies_grants:
                visible.append(AccessGrant.scope == SCOPE_ALL_STUDIES)
            query = query.where(or_(*visible))
        query = query.order_by(User.user_name, AccessGrant.role, AccessGrant.granted_at)
        return list((await self.session.exec(query)).all())

    async def list_reaching_study_with_users(
        self, study_id: uuid.UUID, now: datetime.datetime
    ) -> List[Tuple[AccessGrant, User]]:
        """Unexpired grants that can give access to the study: grants on this study, on all
        studies and on the instance (the caller filters roles without study capabilities)."""
        query = (
            select(AccessGrant, User)
            .join(User, User.id == AccessGrant.user_id)
            .where(
                or_(
                    AccessGrant.study_id == study_id,
                    AccessGrant.scope.in_([SCOPE_ALL_STUDIES, SCOPE_INSTANCE]),
                ),
                _is_unexpired(now),
            )
            .order_by(User.user_name, AccessGrant.role)
        )
        return list((await self.session.exec(query)).all())

    async def list_ids_of_active_users_holding(
        self,
        role: str,
        scope: str,
        now: datetime.datetime,
        only_without_expiry: bool = False,
        excluding_grant_id: Optional[uuid.UUID] = None,
    ) -> Set[uuid.UUID]:
        """Active users with an unexpired stored grant of `role` in `scope`."""
        query = (
            select(AccessGrant.user_id)
            .join(User, User.id == AccessGrant.user_id)
            .where(
                AccessGrant.role == role,
                AccessGrant.scope == scope,
                User.deactivated == False,  # noqa: E712
            )
        )
        if only_without_expiry:
            query = query.where(AccessGrant.expires_at == None)  # noqa: E711
        else:
            query = query.where(_is_unexpired(now))
        if excluding_grant_id is not None:
            query = query.where(AccessGrant.id != excluding_grant_id)
        return {uuid.UUID(str(user_id)) for user_id in (await self.session.exec(query)).all()}

    async def create_with_audit_event(
        self,
        grant: AccessGrant,
        event: AccessAuditEvent,
        replacing: Optional[AccessGrant] = None,
        exception_if_taken: Optional[Exception] = None,
    ) -> AccessGrant:
        """Store the grant and its audit event in one transaction. `replacing` (an expired
        grant with the same key) is removed in the same transaction. When a concurrent request
        stored the same grant first, the unique indexes refuse this one: `exception_if_taken`
        is raised then."""
        if replacing is not None:
            await self.session.delete(replacing)
            # the unique indexes would refuse the new row before the delete is flushed
            await self.session.flush()
        self.session.add(grant)
        self.session.add(event)
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            if exception_if_taken is None:
                raise
            raise exception_if_taken
        await self.session.refresh(grant)
        return grant

    async def delete_with_audit_event(self, grant: AccessGrant, event: AccessAuditEvent) -> None:
        await self.session.delete(grant)
        self.session.add(event)
        await self.session.commit()

    async def list_of_user_with_studies(
        self, user_id: uuid.UUID
    ) -> List[Tuple[AccessGrant, Optional[Study]]]:
        """Every stored grant of the user with its study (None for grants without one)."""
        query = (
            select(AccessGrant, Study)
            .outerjoin(Study, Study.id == AccessGrant.study_id)
            .where(AccessGrant.user_id == user_id)
            .order_by(AccessGrant.scope, AccessGrant.role, AccessGrant.granted_at)
        )
        return list((await self.session.exec(query)).all())

    async def list_study_grants_with_holders(
        self, study_ids: Set[uuid.UUID], source: str
    ) -> List[Tuple[AccessGrant, User, Study]]:
        """Grants of `source` on single studies out of `study_ids`, expired ones included."""
        if not study_ids:
            return []
        query = (
            select(AccessGrant, User, Study)
            .join(User, User.id == AccessGrant.user_id)
            .join(Study, Study.id == AccessGrant.study_id)
            .where(AccessGrant.source == source, AccessGrant.study_id.in_(study_ids))
            .order_by(Study.key, User.user_name, AccessGrant.role)
        )
        return list((await self.session.exec(query)).all())

    async def list_expired_with_holders(
        self, now: datetime.datetime
    ) -> List[Tuple[AccessGrant, User, Optional[Study]]]:
        """Grants whose end has come (`expires_at <= now`, as in the resolver), with their
        holder and, for study grants, the study."""
        query = (
            select(AccessGrant, User, Study)
            .join(User, User.id == AccessGrant.user_id)
            .outerjoin(Study, Study.id == AccessGrant.study_id)
            .where(AccessGrant.expires_at.is_not(None), AccessGrant.expires_at <= now)
        )
        return list((await self.session.exec(query)).all())

    async def delete_all_with_audit_events(
        self, grants_and_events: List[Tuple[AccessGrant, AccessAuditEvent]]
    ) -> None:
        """Delete the grants and store one audit event each, all in one transaction."""
        for grant, event in grants_and_events:
            await self.session.delete(grant)
            self.session.add(event)
        await self.session.commit()


@dataclass(frozen=True)
class AuditEventFilter:
    """Which audit events to list. `user_id` matches the actor and the target."""

    study_id: Optional[uuid.UUID] = None
    user_id: Optional[uuid.UUID] = None
    action: Optional[str] = None
    since: Optional[datetime.datetime] = None

    def apply_to(self, query):
        if self.study_id is not None:
            query = query.where(AccessAuditEvent.study_id == self.study_id)
        if self.user_id is not None:
            query = query.where(
                or_(
                    AccessAuditEvent.actor_user_id == self.user_id,
                    AccessAuditEvent.target_user_id == self.user_id,
                )
            )
        if self.action is not None:
            query = query.where(AccessAuditEvent.action == self.action)
        if self.since is not None:
            query = query.where(AccessAuditEvent.at >= self.since)
        return query


class AccessAuditEventCRUD(DatabaseInteractionBase):
    async def list_filtered(
        self, event_filter: AuditEventFilter, offset: int = 0, limit: Optional[int] = None
    ) -> List[AccessAuditEvent]:
        """Matching events, newest first."""
        query = event_filter.apply_to(select(AccessAuditEvent))
        query = query.order_by(AccessAuditEvent.at.desc(), AccessAuditEvent.id).offset(offset)
        if limit is not None:
            query = query.limit(limit)
        return list((await self.session.exec(query)).all())

    async def list_grant_origins_of_migration(
        self,
    ) -> Set[Tuple[uuid.UUID, Optional[uuid.UUID], str]]:
        """(user id, study id, role) of every grant the migration from the old rights
        created, read from its `migrated` events."""
        query = select(
            AccessAuditEvent.target_user_id, AccessAuditEvent.study_id, AccessAuditEvent.role
        ).where(AccessAuditEvent.action == AuditAction.MIGRATED)
        return {tuple(row) for row in (await self.session.exec(query)).all()}

    async def count_filtered(self, event_filter: AuditEventFilter) -> int:
        query = event_filter.apply_to(select(func.count()).select_from(AccessAuditEvent))
        return (await self.session.exec(query)).one()

    def add_to_transaction(self, event: AccessAuditEvent) -> None:
        """Add the event to the open transaction of the request session without committing.

        Call it right before the CRUD call that stores the audited change: that commit stores
        both, and a failure of either rolls back both. All CRUDs of one request share the
        session.
        """
        self.session.add(event)

    async def append(self, event: AccessAuditEvent) -> AccessAuditEvent:
        """Write one event. The log is append only: there is no update or delete."""
        self.session.add(event)
        await self.session.commit()
        await self.session.refresh(event)
        return event
