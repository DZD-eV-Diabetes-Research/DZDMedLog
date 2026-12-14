from typing import AsyncGenerator, List, Optional, Literal, Sequence, Annotated, Dict, Tuple
from pydantic import validate_email, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError
from fastapi import Depends
import contextlib
from typing import Optional
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import Field, select, delete, Column, JSON, SQLModel
from sqlalchemy.exc import IntegrityError

import uuid
from uuid import UUID

from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model._base_model import MedLogBaseModel, BaseTable, TimestampModel
from medlogserver.model.study import (
    Study,
    StudyCreate,
    StudyCreateAPI,
    StudyUpdate,
)
from medlogserver.model.event import Event, EventCreate, EventCreateAPI
from medlogserver.db._base_crud import create_crud_base
from medlogserver.api.paginator import QueryParamsInterface

log = get_logger()
config = Config()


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

    async def clone(
        self,
        source_study: Study,
        new_display_name: str,
        raise_custom_exception_if_exists: Optional[Exception] = None,
        no_permissions: Optional[bool] = None,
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

        Study and events are written in a single transaction, so a name collision can not
        leave a half-cloned study behind.
        """
        cloned_setup = source_study.model_dump(
            include=set(StudyCreateAPI.model_fields.keys())
        )
        cloned_setup["display_name"] = new_display_name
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

        try:
            self.session.add(new_study)
            # Write the study row before the events that reference it. There is no ORM
            # relationship between Study and Event, so the unit of work does not know
            # that the event rows depend on the study row and is free to emit the event
            # INSERTs first - which a database that actually enforces the foreign key
            # rejects. The flush stays inside the transaction, so a later failure still
            # rolls the study back together with its events.
            await self.session.flush()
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
        except IntegrityError as err:
            await self.session.rollback()
            # Only a duplicate study name is an expected conflict here. Anything else
            # (e.g. a foreign key violation) would be misreported as "name already
            # exists", so log the original before it is translated.
            log.error(f"Cloning study '{source_study.id}' failed: {err}")
            if raise_custom_exception_if_exists:
                raise raise_custom_exception_if_exists
            raise err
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
