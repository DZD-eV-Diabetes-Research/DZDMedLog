from typing import AsyncGenerator, List, Optional, Literal, Sequence, Annotated, Dict
import enum
from pydantic import validate_email, field_validator, model_validator, StringConstraints
from pydantic_core import PydanticCustomError
from fastapi import Depends, HTTPException, status
from typing import Optional
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import Field, select, delete, Column, JSON, SQLModel, desc, and_, func
from datetime import datetime, timezone
from types import SimpleNamespace
import uuid
from uuid import UUID

from medlogserver.db._session import get_async_session, get_async_session_context
from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model._base_model import MedLogBaseModel, BaseTable, TimestampModel
from medlogserver.model.event import Event
from medlogserver.model.interview import Interview
from medlogserver.model.study import ProbandExternalIdNormalization
from medlogserver.db.proband_id import build_proband_external_id_filter
from medlogserver.model.intake import (
    Intake,
    IntakeCreate,
    IntakeUpdate,
    IntakeDetailListItem,
)
from medlogserver.model.intake_rules import (
    INTAKE_PLAUSIBILITY_FIELDS,
    IntakeReference,
    validate_intake_plausibility,
)
from medlogserver.model.drug_data.drug import DrugData
from medlogserver.model.drug_data.api_drug_model_factory import (
    DrugAPIRead,
    drug_to_drugAPI_obj,
)
from medlogserver.db._base_crud import create_crud_base
from medlogserver.api.paginator import QueryParamsInterface

log = get_logger()
config = Config()


class IntakeCRUD(
    create_crud_base(
        table_model=Intake,
        read_model=Intake,
        create_model=IntakeCreate,
        update_model=IntakeUpdate,
    )
):
    async def get_if_belongs_to_study(
        self,
        study_id: uuid.UUID,
        intake_id: uuid.UUID,
        interview_id: Optional[uuid.UUID] = None,
        raise_exception_if_none: Exception = None,
    ) -> Optional[Intake]:
        """The intake, only if it belongs to the study (and to the interview, if given)."""
        query = (
            select(Intake)
            .join(Interview, Interview.id == Intake.interview_id)
            .join(Event, Event.id == Interview.event_id)
            .where(and_(Intake.id == intake_id, Event.study_id == study_id))
        )
        if interview_id is not None:
            query = query.where(Intake.interview_id == interview_id)
        intake = (await self.session.exec(query)).first()
        if intake is None and raise_exception_if_none:
            raise raise_exception_if_none
        return intake

    async def _plausibility_reference(
        self, interview_id: Optional[UUID]
    ) -> IntakeReference:
        """Build the reference dates for the rules from the parent interview.

        The "was this taken today?" rules are checked against the day the
        interview was started, not against the server date, so an interview that
        stays open across midnight or an entry that is corrected on a later day
        does not turn a correct answer into a contradiction (issue #338).
        """
        interview = await self._get_interview(interview_id)
        return IntakeReference.for_interview_start(
            getattr(interview, "interview_start_time_utc", None)
        )

    async def _get_interview(self, interview_id: Optional[UUID]) -> Optional[Interview]:
        if interview_id is None:
            return None
        return (
            await self.session.exec(
                select(Interview).where(Interview.id == interview_id)
            )
        ).one_or_none()

    async def _mark_interview_has_taken_meds(self, interview_id: Optional[UUID]):
        """Set `proband_has_taken_meds` of the parent interview to true (issue #404).

        An interview answered with "no meds taken" that gets an intake later would
        otherwise contradict its own data. The change is only added to the session;
        it is committed together with the new intake.
        """
        interview = await self._get_interview(interview_id)
        if interview is not None and not interview.proband_has_taken_meds:
            interview.proband_has_taken_meds = True
            self.session.add(interview)

    async def create(
        self,
        obj: IntakeCreate,
        exists_ok: bool = False,
        raise_custom_exception_if_exists: Optional[Exception] = None,
        skip_plausibility_checks: bool = False,
    ) -> Intake:
        """Create an intake after checking it against the plausibility rules.

        The checks live here and not in the route so that every writer is
        covered by the same rules. `skip_plausibility_checks` exists for bulk
        imports of pre-existing data (provisioning), which must not be rejected
        for contradictions that were allowed when the data was recorded.
        """
        if not skip_plausibility_checks:
            validate_intake_plausibility(
                obj,
                reference=await self._plausibility_reference(
                    getattr(obj, "interview_id", None)
                ),
            )
        await self._mark_interview_has_taken_meds(getattr(obj, "interview_id", None))
        return await super().create(
            obj,
            exists_ok=exists_ok,
            raise_custom_exception_if_exists=raise_custom_exception_if_exists,
        )

    async def update(
        self,
        update_obj: IntakeUpdate | Intake,
        id_: Optional[UUID] = None,
        raise_exception_if_not_exists: Optional[Exception] = None,
        skip_plausibility_checks: bool = False,
    ) -> Intake:
        """Update an intake after checking the *merged* record.

        The generic `update()` merges the payload field by field onto the row
        without revalidating, so a PATCH that only sends `intake_end_date` would
        never be checked against the start date already stored. The merged view
        is built here and handed to the rules.

        Only rules that concern a field the request actually sent are enforced,
        see `validate_intake_plausibility()`.
        """
        if not skip_plausibility_checks:
            merge_id = id_ if id_ is not None else getattr(update_obj, "id", None)
            if merge_id is None:
                raise ValueError("No id_ (primary key) provided. Could not update")
            current = await self._get(
                id_=merge_id, raise_exception_if_none=raise_exception_if_not_exists
            )
            if current is not None:
                # Mirror what the generic update() will actually write.
                changed = {
                    k: v
                    for k, v in update_obj.model_dump(exclude_unset=True).items()
                    if k in IntakeUpdate.model_fields
                }
                # A plain namespace instead of a copy of the ORM object, so the
                # merged view can never end up attached to the session.
                merged = SimpleNamespace(
                    **{
                        field: changed.get(field, getattr(current, field, None))
                        for field in INTAKE_PLAUSIBILITY_FIELDS
                    }
                )
                validate_intake_plausibility(
                    merged,
                    reference=await self._plausibility_reference(
                        getattr(current, "interview_id", None)
                    ),
                    restrict_to_fields=changed.keys(),
                )
        return await super().update(
            update_obj=update_obj,
            id_=id_,
            raise_exception_if_not_exists=raise_exception_if_not_exists,
        )

    async def list(
        self,
        filter_event_id: str = None,
        filter_interview_id: str = None,
        filter_proband_external_id: str = None,
        filter_study_id: str = None,
        proband_external_id_normalization: ProbandExternalIdNormalization = ProbandExternalIdNormalization.NONE,
        pagination: Optional[QueryParamsInterface] = None,
    ) -> List[Intake]:
        query = select(Intake)
        # prepare joins
        if filter_study_id:
            query = query.join(Interview).join(Event)
        elif filter_event_id or filter_proband_external_id:
            query = query.join(Interview)
        # prepare where filters
        if filter_study_id:
            query = query.where(Event.study_id == filter_study_id)
        if filter_event_id:
            query = query.where(Interview.event_id == filter_event_id)
        if filter_proband_external_id:
            query = query.where(
                build_proband_external_id_filter(
                    Interview.proband_external_id,
                    filter_proband_external_id,
                    proband_external_id_normalization,
                )
            )
        if filter_interview_id:
            query = query.where(Intake.interview_id == filter_interview_id)
        if pagination:
            query = pagination.append_to_query(query)
        results = await self.session.exec(statement=query)
        return results.all()

    async def count(
        self,
        filter_event_id: str = None,
        filter_interview_id: str = None,
        filter_proband_external_id: str = None,
        filter_study_id: str = None,
        proband_external_id_normalization: ProbandExternalIdNormalization = ProbandExternalIdNormalization.NONE,
    ) -> int:
        # Todo that is stupid. we need a batter way to return total count for pagination, then repeat the query.
        return len(
            await self.list(
                filter_event_id=filter_event_id,
                filter_interview_id=filter_interview_id,
                filter_proband_external_id=filter_proband_external_id,
                filter_study_id=filter_study_id,
                proband_external_id_normalization=proband_external_id_normalization,
            )
        )

    async def list_detailed(
        self,
        filter_event_id: str = None,
        filter_interview_id: str = None,
        filter_proband_external_id: str = None,
        filter_study_id: str = None,
        proband_external_id_normalization: ProbandExternalIdNormalization = ProbandExternalIdNormalization.NONE,
        pagination: Optional[QueryParamsInterface] = None,
    ) -> List[IntakeDetailListItem]:
        query = select(Intake, Interview, Event).select_from(Intake)
        query = query.join(Interview).join(Event)
        # prepare where filters
        if filter_study_id:
            query = query.where(Event.study_id == filter_study_id)
        if filter_event_id:
            query = query.where(Interview.event_id == filter_event_id)
        if filter_proband_external_id:
            query = query.where(
                build_proband_external_id_filter(
                    Interview.proband_external_id,
                    filter_proband_external_id,
                    proband_external_id_normalization,
                )
            )
        if filter_interview_id:
            query = query.where(Intake.interview_id == filter_interview_id)
        if pagination:
            query = pagination.append_to_query(query)
        results = await self.session.exec(statement=query)
        detailed_intakes: List[IntakeDetailListItem] = []
        for intake, interview, event in results:
            drug_read: DrugAPIRead = None
            drug_result = await self.session.exec(
                select(DrugData).where(DrugData.id == intake.drug_id)
            )
            drug = drug_result.one()
            drug_read = await drug_to_drugAPI_obj(drug)
            detailed_intakes.append(
                IntakeDetailListItem(
                    **intake.model_dump(),
                    event=event,
                    interview=interview,
                    drug=drug_read,
                )
            )

        return detailed_intakes

    async def list_last_completed_interview_intakes_by_proband(
        self,
        study_id: str | uuid.UUID,
        proband_external_id: str,
        raise_exception_if_no_last_interview: Exception = None,
        proband_external_id_normalization: ProbandExternalIdNormalization = ProbandExternalIdNormalization.NONE,
        pagination: Optional[QueryParamsInterface] = None,
    ) -> List[Intake]:
        last_interview_query = select(Interview).join(Event)
        last_interview_query = last_interview_query.where(
            and_(
                build_proband_external_id_filter(
                    Interview.proband_external_id,
                    proband_external_id,
                    proband_external_id_normalization,
                ),
                Event.study_id == study_id,
            )
        )
        last_interview_query = last_interview_query.order_by(
            desc(Interview.interview_end_time_utc)
        ).limit(1)

        last_interview_results = await self.session.exec(statement=last_interview_query)
        last_interview: Interview = last_interview_results.one_or_none()

        if last_interview is None:
            if raise_exception_if_no_last_interview:
                raise raise_exception_if_no_last_interview
            return []

        query = (
            select(Intake)
            .where(Intake.interview_id == last_interview.id)
            .order_by(Intake.created_at)
        )
        if pagination:
            query = pagination.append_to_query(query)

        results = await self.session.exec(statement=query)
        intakes: Sequence[Intake] = results.all()
        return intakes

    async def get(
        self,
        id_: str | UUID,
        study_id: str | UUID = None,
        raise_exception_if_none: Exception = None,
    ) -> Optional[Intake]:
        """_summary_

        Args:
            intake_id (str | UUID): _description_
            study_id (str | UUID, optional): Study id can be provied optional for some extra security on cost of perfomance. This way we check if the intake is part of the study. Defaults to None.
            raise_exception_if_none (Exception, optional): _description_. Defaults to None.

        Raises:
            raise_exception_if_none: _description_

        Returns:
            Optional[Intake]: _description_
        """
        query = select(Intake)
        if study_id:
            # caller provided a study id to double check if Interview runs under this study.
            query = query.join(Interview).join(Event).where(Event.study_id == study_id)
        query = query.where(Intake.id == id_)
        results = await self.session.exec(statement=query)
        intake: Intake | None = results.one_or_none()
        if intake is None and raise_exception_if_none:
            raise raise_exception_if_none
        return intake

    async def assert_belongs_to_study(
        self,
        intake_id: UUID,
        study_id: UUID,
        interview_id: UUID = None,
        raise_exception_if_not=None,
    ) -> bool:
        query = (
            select(Intake)
            .join(Interview)
            .join(Event)
            .where(and_(Event.study_id == study_id, Intake.id == intake_id))
        )
        if interview_id is not None:
            query = query.where(Interview.id == interview_id)
        log.debug(f"##query: {query}")
        results = await self.session.exec(statement=query)

        intake: Event | None = results.first()
        log.debug(f"##query: {query} \nRESULT: {intake}")
        if intake is None:
            if raise_exception_if_not:
                raise raise_exception_if_not
            return False
        return True

    async def interview_has_intakes(self, interview_id: UUID) -> bool:
        query = select(Intake.id).where(Intake.interview_id == interview_id).limit(1)
        return (await self.session.exec(query)).first() is not None

    async def delete_by_interview_id(self, interview_id: UUID) -> None:
        await self.session.exec(
            delete(Intake).where(Intake.interview_id == interview_id)
        )
        await self.session.commit()
