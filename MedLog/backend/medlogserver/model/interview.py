from typing import AsyncGenerator, List, Optional, Literal, Sequence, Annotated
from pydantic import (
    validate_email,
    validator,
    StringConstraints,
    field_validator,
    ValidationInfo,
    computed_field,
)
from pydantic_core import PydanticCustomError
from fastapi import Depends
import contextlib
from typing import Optional
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import Field, select, delete, Column, JSON, SQLModel, desc
from sqlalchemy.sql.operators import is_not, is_
from datetime import datetime, timedelta, timezone
import uuid
from uuid import UUID

from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model._base_model import MedLogBaseModel, BaseTable, TimestampModel
from medlogserver.model.event import Event

# TODO: this generated a circular import we need to seperate model and crud classes
# from medlogserver.db.interview_auth import InterviewAuthRefreshTokenCRUD


log = get_logger()
config = Config()


class InterviewUpdateAPI(MedLogBaseModel, table=False):
    interview_start_time_utc: Optional[datetime] = Field(
        default=None,
    )
    interview_end_time_utc: Optional[datetime] = Field(default=None)
    proband_has_taken_meds: Optional[bool] = Field(default=None)
    event_type: Optional[str] = Field(
        default=None,
        max_length=64,
        description=(
            "The event type this interview actually was (e.g. an on-site visit or a remote interview). "
            "Depends on the `event_type_mode` of the event: "
            "`fixed`: set from the event, a different value is rejected. "
            "`default`: the event's `event_type` is used if left out. "
            "`required_choice`: must be one of the configured event types. "
            "`null` (no mode): must be left out."
        ),
        schema_extra={"examples": ["remote interview"]},
    )


class InterviewCreateAPI(InterviewUpdateAPI, table=False):
    proband_external_id: str = Field(
        # Hard length cap (issue #318, item 6): this value is fed into the study's
        # regex on every interview creation; re has no match timeout, so bound the
        # input feeding the matcher. 256 is far above any real external proband ID.
        # (Kept in sync with medlogserver.api.proband_id.MAX_PROBAND_ID_LENGTH.)
        max_length=256,
        description="A unique ID given to the proband from the studies external proband management system",
    )
    interview_start_time_utc: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
        description="Defaults to current time.",
    )
    interview_end_time_utc: Optional[datetime] = Field(default=None)
    proband_has_taken_meds: bool = Field()


class InterviewCreate(InterviewCreateAPI, table=False):
    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    event_id: uuid.UUID = Field(foreign_key="event.id")
    interviewer_user_id: uuid.UUID = Field(foreign_key="user.id")


class InterviewUpdate(InterviewCreateAPI, table=False):
    pass


class Interview(InterviewCreate, BaseTable, TimestampModel, table=True):
    __tablename__ = "interview"
    id: uuid.UUID = Field(
        primary_key=True,
        index=True,
        nullable=False,
        unique=True,
        # sa_column_kwargs={"server_default": text("gen_random_uuid()")},
    )


def interview_self_delete_until(created_at: datetime) -> datetime:
    """End of the window in which the creating interviewer can delete an interview (#409).

    Counted from when the interview was entered (`created_at`), not from the interview
    date, because interviews are often entered after the fact. Naive UTC like `created_at`.
    """
    return created_at + timedelta(hours=config.INTERVIEW_SELF_DELETE_WINDOW_HOURS)


class InterviewRead(InterviewCreate, TimestampModel, table=False):
    # A stored interview always has an id. Without this override the inherited
    # default_factory marks `id` optional in the OpenAPI schema, which breaks the
    # generated frontend types (InterviewRead not assignable to Interview).
    id: uuid.UUID = Field()

    @computed_field(
        description=(
            "Until when (UTC) the interviewer who created the interview can delete it "
            "themselves, counted from `created_at`. They can only do so while the interview "
            "has no intakes. Afterwards, only a study admin can delete it. "
            "Configured with `INTERVIEW_SELF_DELETE_WINDOW_HOURS`."
        )
    )
    @property
    def self_delete_until_utc(self) -> datetime:
        return interview_self_delete_until(self.created_at)


class InterviewExport(InterviewCreate, table=False):
    created_at: datetime = Field(exclude=True)
    event_id: uuid.UUID = Field(foreign_key="event.id", exclude=True)
