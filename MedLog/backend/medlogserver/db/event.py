from typing import AsyncGenerator, List, Optional, Literal, Sequence, Annotated, Tuple
from pydantic import validate_email, validator, StringConstraints
from pydantic_core import PydanticCustomError
from fastapi import Depends
import contextlib
from typing import Optional
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import Field, select, delete, Column, JSON, SQLModel, col, func
import uuid
from uuid import UUID


from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model.event import (
    Event,
    EventRead,
    EventUpdate,
    EventCreate,
    EventReadPerProband,
)
from medlogserver.db._base_crud import create_crud_base
from medlogserver.db.interview import Interview
from medlogserver.model.study import ProbandExternalIdNormalization
from medlogserver.db.proband_id import build_proband_external_id_filter
from medlogserver.api.paginator import QueryParamsInterface
from medlogserver.db._base_crud import CRUDBase

log = get_logger()
config = Config()


class EventCRUD(create_crud_base(Event, EventRead, EventCreate, EventUpdate)):
    async def get_if_belongs_to_study(
        self,
        study_id: uuid.UUID,
        event_id: uuid.UUID,
        raise_exception_if_none: Exception = None,
    ) -> Optional[Event]:
        """The event, only if it belongs to the study."""
        query = select(Event).where(Event.id == event_id, Event.study_id == study_id)
        event = (await self.session.exec(query)).first()
        if event is None and raise_exception_if_none:
            raise raise_exception_if_none
        return event

    async def count(
        self,
        filter_study_id: uuid.UUID | str = None,
    ) -> int:
        query = select(func.count()).select_from(Event)
        if filter_study_id:
            query = query.where(Event.study_id == filter_study_id)
        results = await self.session.exec(statement=query)
        return results.first()

    async def get_by_name(
        self,
        study_id: uuid.UUID,
        event_name: str,
    ) -> Optional[Event]:
        """Return the event of the study with exactly this name, or None."""
        query = select(Event).where(
            Event.study_id == study_id, Event.name == event_name
        )
        results = await self.session.exec(statement=query)
        return results.first()

    async def list(
        self,
        filter_study_id: UUID = None,
        pagination: Optional[QueryParamsInterface] = None,
    ) -> List[Event]:
        if isinstance(filter_study_id, str):
            filter_study_id: UUID = UUID(filter_study_id)
        # log.info(f"Event.Config.order_by {Event.Config.order_by}")
        query = select(Event)
        if filter_study_id:
            query = query.where(Event.study_id == filter_study_id)
        if pagination:
            query = pagination.append_to_query(query)
        # log.debug(f"List Event query: {query}")
        results = await self.session.exec(statement=query)
        return results.all()

    async def list_by_proband(
        self,
        proband_id: str = None,
        exlude_empty_events: bool = False,
        filter_study_id: UUID = None,
        proband_external_id_normalization: ProbandExternalIdNormalization = ProbandExternalIdNormalization.NONE,
        pagination: Optional[QueryParamsInterface] = None,
    ) -> List[EventReadPerProband]:
        """List all events that a proband participated"""
        query = select(Event, func.count(col(Interview.id))).join(Interview)
        query = query.where(
            build_proband_external_id_filter(
                Interview.proband_external_id,
                proband_id,
                proband_external_id_normalization,
            )
        )

        if filter_study_id:
            query = query.where(Event.study_id == filter_study_id)
        if pagination:
            query = pagination.append_to_query(query)
        query = query.group_by(Event)

        log.debug(f"List Event query: {query}")
        query_result = await self.session.exec(statement=query)
        event_obj_with_proband_count: List[Tuple[Event, int]] = query_result.all()
        if not exlude_empty_events:
            #  we need to include event with no interview for this proband
            all_study_events: Sequence[Event] = await self.list(
                filter_study_id=filter_study_id
            )
            for event in all_study_events:
                if event not in [res[0] for res in event_obj_with_proband_count]:
                    event_obj_with_proband_count.append((event, 0))

        # cast from Event to EventReadPerProband.
        # todo: this is a little bit awkward/hard-to-read. Maybe there is a better option
        results = [
            EventReadPerProband(
                proband_id=proband_id,
                proband_interview_count=res[1],
                **res[0].model_dump(),
            )
            for res in event_obj_with_proband_count
        ]
        log.debug(results)
        return results

    async def reorder_events(self, ids: List[uuid.UUID]) -> List[EventRead]:
        log.debug(("reorder_events ids:", ids))
        query = select(Event).where(col(Event.id).in_(ids))
        log.debug(query)
        sequence = 10
        query_result = await self.session.exec(statement=query)
        event_objs: List[Event] = query_result.all()
        for event_id in ids:
            next_event = next((e for e in event_objs if e.id == event_id), None)
            # maybe event was deleted in the background by other user. therefore we catch if id is not existent in event list
            if next_event is not None:
                next_event.order_position = sequence
                sequence += 10
        # save/commit new event order
        self.session.add_all(event_objs)
        await self.session.commit()
        return event_objs
