"""Database access for grants and the access audit log."""

from dataclasses import dataclass
import datetime
from typing import TYPE_CHECKING, Callable, Dict, FrozenSet, List, Optional, Set, Tuple
import uuid

from sqlalchemy import false, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlmodel import delete, func, or_, select

from medlogserver.api.paginator import QueryParamsInterface
from medlogserver.db._base_crud import DatabaseInteractionBase
from medlogserver.model.access_grant import AccessAuditEvent, AccessGrant, AuditAction
from medlogserver.model.study import Study
from medlogserver.model.user import User

if TYPE_CHECKING:
    from medlogserver.access.oidc_sync import GrantKey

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


@dataclass(frozen=True)
class GrantListFilter:
    """Which stored grants to list. `visibility=None` means every grant."""

    now: datetime.datetime
    user_id: Optional[uuid.UUID] = None
    study_id: Optional[uuid.UUID] = None
    scope: Optional[str] = None
    source: Optional[str] = None
    include_expired: bool = False
    visibility: Optional[GrantVisibility] = None

    def apply_to(self, query):
        if self.user_id is not None:
            query = query.where(AccessGrant.user_id == self.user_id)
        if self.study_id is not None:
            query = query.where(AccessGrant.study_id == self.study_id)
        if self.scope is not None:
            query = query.where(AccessGrant.scope == self.scope)
        if self.source is not None:
            query = query.where(AccessGrant.source == self.source)
        if not self.include_expired:
            query = query.where(_is_unexpired(self.now))
        if self.visibility is not None:
            visible = [AccessGrant.user_id == self.visibility.own_user_id]
            if self.visibility.managed_study_ids:
                visible.append(AccessGrant.study_id.in_(self.visibility.managed_study_ids))
            if self.visibility.includes_all_studies_grants:
                visible.append(AccessGrant.scope == SCOPE_ALL_STUDIES)
            query = query.where(or_(*visible))
        return query


def _grant_list_order(pagination: QueryParamsInterface) -> list:
    """The sort keys of the grant list: the requested field first, then user name, role and
    grant time, and the id last, so that pages neither repeat nor skip grants of equal keys.

    The requested field is looked up on `AccessGrant` instead of passed on as a name: the query
    also selects `User`, and a bare name such as `id` would be ambiguous between the tables.
    """
    default_columns = [User.user_name, AccessGrant.role, AccessGrant.granted_at]
    if pagination.order_by is None:
        leading_columns = default_columns
        default_columns = []
    else:
        leading_columns = [getattr(AccessGrant, pagination.order_by)]
    if pagination.order_desc:
        leading_columns = [column.desc() for column in leading_columns]
    return leading_columns + default_columns + [AccessGrant.id]


class AccessGrantCRUD(DatabaseInteractionBase):
    async def list_by_user(self, user_id: uuid.UUID) -> List[AccessGrant]:
        """Every stored grant of the user, expired ones included (the resolver skips them)."""
        query = select(AccessGrant).where(AccessGrant.user_id == user_id)
        return list((await self.session.exec(query)).all())

    async def list_of_user_with_sources(
        self, user_id: uuid.UUID, sources: List[str]
    ) -> List[AccessGrant]:
        query = select(AccessGrant).where(
            AccessGrant.user_id == user_id, AccessGrant.source.in_(sources)
        )
        return list((await self.session.exec(query)).all())

    async def apply_oidc_sync(
        self,
        user_id: uuid.UUID,
        source: str,
        keys_to_create: List["GrantKey"],
        grant_ids_to_delete: List[uuid.UUID],
        events_for_applied_changes: Callable[
            [Set[Tuple[str, str, Optional[uuid.UUID]]], Set[uuid.UUID]],
            List[AccessAuditEvent],
        ],
    ) -> None:
        """Delete and create grants of one provider for one user, and store the audit events,
        in one transaction.

        Parallel requests of the same user may sync at the same time (several requests after
        a token refresh). A grant another request deleted first is simply gone; one it created
        first is skipped (`ON CONFLICT DO NOTHING`, which SQLite and PostgreSQL both support)
        instead of failing the request on the unique index. The audit events are built from
        what this call really changed (`events_for_applied_changes` gets the created
        (role, scope, study id) keys and the deleted ids), so each change is recorded once.
        """
        deleted_ids: Set[uuid.UUID] = set()
        created_keys: Set[Tuple[str, str, Optional[uuid.UUID]]] = set()
        if grant_ids_to_delete:
            result = await self.session.execute(
                delete(AccessGrant)
                .where(AccessGrant.id.in_(grant_ids_to_delete))
                .returning(AccessGrant.id)
            )
            deleted_ids = set(result.scalars().all())
        if keys_to_create:
            insert = (
                postgresql_insert
                if self.session.bind.dialect.name == "postgresql"
                else sqlite_insert
            )
            rows = [
                AccessGrant(
                    user_id=user_id,
                    role=key.role,
                    scope=key.scope,
                    study_id=key.study_id,
                    source=source,
                ).model_dump()
                for key in keys_to_create
            ]
            result = await self.session.execute(
                insert(AccessGrant)
                .values(rows)
                .on_conflict_do_nothing()
                .returning(AccessGrant.role, AccessGrant.scope, AccessGrant.study_id)
            )
            created_keys = {(row.role, row.scope, row.study_id) for row in result.all()}
        for event in events_for_applied_changes(created_keys, deleted_ids):
            self.session.add(event)
        await self.session.commit()

    async def list_with_holders_by_role_and_source(
        self, role: str, source: str
    ) -> List[Tuple[AccessGrant, User]]:
        """Every grant of `role` from `source`, with its holder (deactivated ones included)."""
        query = (
            select(AccessGrant, User)
            .join(User, User.id == AccessGrant.user_id)
            .where(AccessGrant.role == role, AccessGrant.source == source)
        )
        return list((await self.session.exec(query)).all())

    async def list_oidc_grants_of_other_providers_with_holders(
        self, known_sources: List[str]
    ) -> List[Tuple[AccessGrant, User]]:
        """Grants with an `oidc:` source that is not in `known_sources`, with their holder."""
        query = (
            select(AccessGrant, User)
            .join(User, User.id == AccessGrant.user_id)
            .where(AccessGrant.source.startswith("oidc:"), AccessGrant.source.not_in(known_sources))
        )
        return list((await self.session.exec(query)).all())

    async def change_sources_with_audit_events(
        self, changes: List[Tuple[AccessGrant, str, AccessAuditEvent]]
    ) -> None:
        """Give each grant its new source, and store one audit event each, in one transaction.
        A grant whose new source would duplicate an existing grant is deleted instead: the
        existing one already gives the same."""
        for grant, new_source, event in changes:
            duplicate = await self.find_same_grant(
                grant.user_id, grant.role, grant.scope, grant.study_id, new_source
            )
            if duplicate is not None:
                await self.session.delete(grant)
            else:
                grant.source = new_source
                self.session.add(grant)
            self.session.add(event)
        await self.session.commit()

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
        self, grant_filter: GrantListFilter, pagination: QueryParamsInterface
    ) -> List[Tuple[AccessGrant, User]]:
        """One page of the matching grants with their user. Without `order_by` they come by
        user name, role and grant time."""
        query = grant_filter.apply_to(
            select(AccessGrant, User).join(User, User.id == AccessGrant.user_id)
        )
        query = pagination.append_to_query(query, ignore_order_by=True)
        query = query.order_by(*_grant_list_order(pagination))
        return list((await self.session.exec(query)).all())

    async def count_with_users(self, grant_filter: GrantListFilter) -> int:
        query = grant_filter.apply_to(
            select(func.count())
            .select_from(AccessGrant)
            .join(User, User.id == AccessGrant.user_id)
        )
        return (await self.session.exec(query)).one()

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

    async def lock_grants_of_role_until_commit(self, role: str, scope: str) -> None:
        """Make other sessions that lock the same grants wait until this session commits or
        rolls back.

        A rule that counts these grants and then deletes one, or deactivates a holder, is
        check-then-act: two requests that each still see the other's grant would both pass.
        Lock first and count afterwards, in the transaction that stores the change.

        PostgreSQL locks the rows (`SELECT ... FOR UPDATE`). Under READ COMMITTED every later
        statement reads with a fresh snapshot, so a count after the lock sees what the request
        it waited for committed. SQLite has no row locks, and its driver begins a transaction
        only before a write, so earlier reads hold nothing. An UPDATE that matches no row
        takes the database write lock there, inside the session's own transaction.
        """
        if self.session.bind.dialect.name == "postgresql":
            query = (
                select(AccessGrant.id)
                .where(AccessGrant.role == role, AccessGrant.scope == scope)
                # the same order in every request, so two lockers can not deadlock
                .order_by(AccessGrant.id)
                .with_for_update()
            )
            (await self.session.exec(query)).all()
            return
        await self.session.exec(
            update(AccessGrant)
            .where(false())
            .values(role=AccessGrant.role)
            .execution_options(synchronize_session=False)
        )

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
        self,
        event_filter: AuditEventFilter,
        pagination: Optional[QueryParamsInterface] = None,
    ) -> List[AccessAuditEvent]:
        """Matching events: one page in the order the pagination asks for, or all of them
        newest first."""
        query = event_filter.apply_to(select(AccessAuditEvent))
        if pagination is None:
            query = query.order_by(AccessAuditEvent.at.desc())
        else:
            query = pagination.append_to_query(query)
        # Events can share their time, and any other sort field repeats: without a unique last
        # sort key, pages could repeat or skip events.
        query = query.order_by(AccessAuditEvent.id)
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

    async def map_providers_of_legacy_grants(
        self, user_id: uuid.UUID
    ) -> Dict[Tuple[str, str, Optional[uuid.UUID]], FrozenSet[str]]:
        """(role, scope, study id) -> providers that could have given it, for the `legacy`
        grants of this user: recorded in `details.oidc_providers` by the migration (`migrated`)
        and by the startup step for grants of providers no longer configured
        (`grant_source_changed`). The latest record wins."""
        query = (
            select(AccessAuditEvent)
            .where(
                AccessAuditEvent.action.in_(
                    [AuditAction.MIGRATED, AuditAction.GRANT_SOURCE_CHANGED]
                ),
                AccessAuditEvent.source == "legacy",
                AccessAuditEvent.target_user_id == user_id,
            )
            .order_by(AccessAuditEvent.at)
        )
        providers_by_key = {}
        for event in (await self.session.exec(query)).all():
            providers = (event.details or {}).get("oidc_providers")
            if providers is not None:
                providers_by_key[(event.role, event.scope, event.study_id)] = frozenset(providers)
        return providers_by_key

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
