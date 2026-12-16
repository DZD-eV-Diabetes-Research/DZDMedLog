from typing import AsyncGenerator, List, Optional, Literal, Sequence, Annotated, Dict, Tuple
from pydantic import validate_email, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError
from fastapi import Depends
import contextlib
from dataclasses import dataclass
from typing import Optional
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import Field, select, delete, Column, JSON, SQLModel
import sqlalchemy as sa
from sqlalchemy import event as sa_event, orm as sa_orm
from sqlalchemy.exc import IntegrityError

import uuid
from uuid import UUID

from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model._base_model import MedLogBaseModel, BaseTable, TimestampModel
from medlogserver.model.access_grant import AccessAuditEvent
from medlogserver.model.study import (
    Study,
    StudyCreate,
    StudyCreateAPI,
    StudyUpdate,
    study_key_base,
    unique_study_key,
)
from medlogserver.model.event import Event, EventCreate, EventCreateAPI
from medlogserver.db._base_crud import create_crud_base
from medlogserver.api.paginator import QueryParamsInterface

log = get_logger()
config = Config()


# A listener rather than a step in the StudyCRUD methods: it also covers the generic
# `create` of the CRUD base (provisioning files) and several studies added in one flush.
# It lives here and not next to the model because it queries the database. Every code path
# that inserts studies goes through StudyCRUD, so importing this module registers it in
# time; an insert without it fails loudly on the NOT NULL key column.
@sa_event.listens_for(Study, "before_insert")
def fill_missing_study_key(mapper, connection, target: Study) -> None:
    """Give every new study without an explicit key a unique key derived from its name.

    Not safe against two concurrent transactions creating names with the same slug: the
    second one fails on the unique index. Rare (study creation is an admin action); a
    retry gets the next number.
    """
    if target.key:
        return
    base = study_key_base(target.display_name)
    study_table = Study.__table__
    taken = set(
        connection.execute(
            sa.select(study_table.c.key).where(
                sa.or_(
                    study_table.c.key == base,
                    study_table.c.key.like(f"{base}-%"),
                )
            )
        ).scalars()
    )
    # Studies added in the same flush are not in the database yet, but have their key.
    session = sa_orm.object_session(target)
    if session is not None:
        taken |= {
            pending.key
            for pending in session.new
            if isinstance(pending, Study) and pending is not target and pending.key
        }
    target.key = unique_study_key(base, taken)


@dataclass
class NameOrKeyConflict:
    """What to raise when a study write fails on a taken name or a taken key."""

    name_taken: Exception
    key_taken: Exception


class StudyCRUD(
    create_crud_base(
        table_model=Study,
        read_model=Study,
        create_model=StudyCreate,
        update_model=StudyUpdate,
    )
):
    async def list(
        self,
        show_deactivated: bool = False,
        pagination: Optional[QueryParamsInterface] = None,
    ) -> List[Study]:
        query = select(Study)
        if not show_deactivated:
            query = query.where(Study.deactivated == False)
        if pagination:
            query = pagination.append_to_query(query)
        results = await self.session.exec(statement=query)
        return results.all()

    async def list_access_states(self) -> List[Tuple[UUID, bool, bool, Optional[str]]]:
        """(id, no_permissions, deactivated, display_name) of every study, deactivated
        ones included: the input of the access resolver."""
        query = select(
            Study.id, Study.no_permissions, Study.deactivated, Study.display_name
        )
        return list((await self.session.exec(query)).all())

    async def list_ids_keys_and_names(self) -> List[Tuple[UUID, str, Optional[str]]]:
        """(id, key, display_name) of every study, deactivated ones included."""
        query = select(Study.id, Study.key, Study.display_name)
        return list((await self.session.exec(query)).all())

    async def get(
        self,
        study_id: str | UUID,
        show_deactivated: bool = False,
        raise_exception_if_none: Exception = None,
    ) -> Optional[Study]:
        query = select(Study).where(Study.id == study_id)
        if not show_deactivated:
            query = query.where(Study.deactivated == False)

        results = await self.session.exec(statement=query)
        study: Study | None = results.one_or_none()
        log.debug(f"study {study}")
        if study is None and raise_exception_if_none:
            raise raise_exception_if_none
        return study

    async def get_by_name(
        self,
        study_name: str,
        show_deactivated: bool = False,
        raise_exception_if_none: Exception = None,
    ) -> Optional[Study]:
        query = select(Study).where(Study.display_name == study_name)
        if not show_deactivated:
            query = query.where(Study.deactivated == False)

        results = await self.session.exec(statement=query)
        study: Study | None = results.one_or_none()
        if study is None and raise_exception_if_none:
            raise raise_exception_if_none
        return study

    async def get_by_key(self, key: str) -> Optional[Study]:
        """The study with this key, deactivated ones included: keys are unique over all."""
        return (await self.session.exec(select(Study).where(Study.key == key))).one_or_none()

    async def _raise_name_or_key_conflict(
        self,
        error: IntegrityError,
        display_name: Optional[str],
        key: Optional[str],
        exceptions: "NameOrKeyConflict",
        excluding_study_id: Optional[UUID] = None,
    ) -> None:
        """After a failed write: raise the conflict that explains it.

        Classified by querying again after the rollback, not by the error text, which
        differs between database backends and versions.
        """
        await self.session.rollback()
        if display_name is not None:
            same_name = await self.get_by_name(display_name, show_deactivated=True)
            if same_name is not None and same_name.id != excluding_study_id:
                raise exceptions.name_taken
        if key is not None:
            same_key = await self.get_by_key(key)
            if same_key is not None and same_key.id != excluding_study_id:
                raise exceptions.key_taken
        raise error

    def _add_creation_audit_event(
        self, audit_event: AccessAuditEvent, new_study: Study
    ) -> None:
        """Stage the audit event of a study creation, completed with the study's id, key and
        open access flag. Call it after the study row was flushed: a derived key is only
        known then (see `fill_missing_study_key`)."""
        audit_event.study_id = new_study.id
        audit_event.details = {
            **(audit_event.details or {}),
            "study_key": new_study.key,
            "no_permissions": new_study.no_permissions,
        }
        self.session.add(audit_event)

    async def _rollback_and_raise_conflict(
        self,
        error: IntegrityError,
        display_name: Optional[str],
        key: Optional[str],
        conflicts: Optional["NameOrKeyConflict"],
    ) -> None:
        if conflicts is None:
            await self.session.rollback()
            raise error
        await self._raise_name_or_key_conflict(error, display_name, key, conflicts)

    async def create_with_audit_event(
        self,
        study_create: StudyCreate,
        audit_event: AccessAuditEvent,
        conflicts: Optional["NameOrKeyConflict"] = None,
    ) -> Study:
        """Create a study and the audit event of its creation in one transaction.

        Without an explicit key one is derived from the name. A taken name or a taken
        explicit key raises the matching exception of `conflicts`, or without `conflicts`
        the database error."""
        new_study = Study.model_validate(study_create)
        self.session.add(new_study)
        try:
            await self.session.flush()
            self._add_creation_audit_event(audit_event, new_study)
            await self.session.commit()
        except IntegrityError as error:
            await self._rollback_and_raise_conflict(
                error, study_create.display_name, study_create.key, conflicts
            )
        await self.session.refresh(new_study)
        return new_study

    async def update_unless_name_or_key_taken(
        self, study_id: UUID, study_update: StudyUpdate, conflicts: "NameOrKeyConflict"
    ) -> Study:
        try:
            return await self.update(id_=study_id, update_obj=study_update)
        except IntegrityError as error:
            changes = study_update.model_dump(exclude_unset=True)
            await self._raise_name_or_key_conflict(
                error,
                changes.get("display_name"),
                changes.get("key"),
                conflicts,
                excluding_study_id=study_id,
            )

    async def clone(
        self,
        source_study: Study,
        new_display_name: str,
        audit_event: AccessAuditEvent,
        conflicts: Optional["NameOrKeyConflict"] = None,
        no_permissions: Optional[bool] = None,
        new_key: Optional[str] = None,
    ) -> Study:
        """Create a new study from an existing one: same configuration, same event structure.

        `no_permissions` given: the clone gets this value instead of the source's.

        Copied is everything that makes up the *setup* of the source study - all
        `StudyCreateAPI` fields (proband ID pattern/error text/normalization/example and
        the `no_permissions` flag) plus one new event per source event with all
        `EventCreateAPI` fields (name, `order_position`, `external_id`, `event_type_mode`,
        `event_type`). Deriving the copied fields from `StudyCreateAPI`/`EventCreateAPI`
        (instead of explicit lists) means future setup fields are cloned automatically.

        Explicitly *not* copied: collected data (interviews, intakes) and study
        permissions - a clone starts empty and, like a freshly created study, is only
        accessible to instance admins until permissions are granted. The clone is always
        created as active, even when the source study is deactivated.

        Study, events and `audit_event` (the record of the creation, completed like in
        `create_with_audit_event`) are written in a single transaction, so a name collision
        can not leave a half-cloned study behind.
        """
        cloned_setup = source_study.model_dump(
            include=set(StudyCreateAPI.model_fields.keys())
        )
        cloned_setup["display_name"] = new_display_name
        # Never the source's key: keys are unique, and the clone is another study.
        cloned_setup["key"] = new_key
        if no_permissions is not None:
            cloned_setup["no_permissions"] = no_permissions
        new_study = Study.model_validate(StudyCreate(**cloned_setup))

        source_events_query = (
            select(Event)
            .where(Event.study_id == source_study.id)
            .order_by(Event.order_position)
        )
        source_events: List[Event] = (
            await self.session.exec(source_events_query)
        ).all()

        source_study_id = source_study.id
        try:
            self.session.add(new_study)
            # Write the study row before the events that reference it. There is no ORM
            # relationship between Study and Event, so the unit of work does not know
            # that the event rows depend on the study row and is free to emit the event
            # INSERTs first - which a database that actually enforces the foreign key
            # rejects. The flush stays inside the transaction, so a later failure still
            # rolls the study back together with its events.
            await self.session.flush()
            self._add_creation_audit_event(audit_event, new_study)
            for source_event in source_events:
                cloned_event_setup = source_event.model_dump(
                    include=set(EventCreateAPI.model_fields.keys())
                )
                self.session.add(
                    Event.model_validate(
                        EventCreate(**cloned_event_setup, study_id=new_study.id)
                    )
                )
            await self.session.commit()
        except IntegrityError as error:
            # source_study is expired after the failed flush: log with the id read before.
            log.error(f"Cloning study '{source_study_id}' failed: {error}")
            await self._rollback_and_raise_conflict(
                error, new_display_name, new_key, conflicts
            )
        await self.session.refresh(new_study)
        log.debug(
            f"Cloned study '{source_study.display_name}' ({source_study.id}) into "
            f"'{new_study.display_name}' ({new_study.id}) with {len(source_events)} event(s)"
        )
        return new_study

    async def disable(
        self,
        study_id: str | UUID,
        raise_exception_if_not_exists=None,
        raise_exception_if_allready_deactivated=None,
    ) -> bool:
        study = await self.get(
            study_id=study_id,
            raise_exception_if_none=raise_exception_if_not_exists,
            show_deactivated=True,
        )
        if study.deactivated and raise_exception_if_allready_deactivated:
            raise raise_exception_if_allready_deactivated
        study.deactivated = True
        self.session.add(study)
        await self.session.commit()
        await self.session.refresh(study)
        return study
