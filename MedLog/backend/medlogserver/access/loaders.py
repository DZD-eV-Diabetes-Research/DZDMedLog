"""Load an object only if it belongs to the study in the path.

Every per study route that takes an object id loads the object through one of these helpers.
An object of another study answers 404, exactly like an object that does not exist, so a right
on study A never reaches into study B. The queries live in the CRUD classes
(`get_if_belongs_to_study`); these helpers only fix the uniform 404 answer.
"""

from typing import Optional
import uuid

from fastapi import Depends, Path

from medlogserver.access.errors import object_not_found
from medlogserver.access.errors import study_not_found
from medlogserver.db.event import EventCRUD
from medlogserver.db.intake import IntakeCRUD
from medlogserver.db.interview import InterviewCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.model.event import Event
from medlogserver.model.intake import Intake
from medlogserver.model.interview import Interview
from medlogserver.model.study import Study
from medlogserver.model.worker_job import WorkerJob


async def load_study(study_crud: StudyCRUD, study_id: uuid.UUID) -> Study:
    """The study of the path, deactivated or not. The guard has already decided that the
    caller may see it; a study deleted in the meantime answers 404."""
    return await study_crud.get(
        study_id, show_deactivated=True, raise_exception_if_none=study_not_found(study_id)
    )


async def get_study_of_path(
    study_id: uuid.UUID = Path(), study_crud: StudyCRUD = Depends(StudyCRUD.get_crud)
) -> Study:
    """Dependency form of `load_study`. Declare it after the route's guard: the guard decides
    whether the caller may see the study at all."""
    return await load_study(study_crud, study_id)


async def load_event_in_study(
    event_crud: EventCRUD, study_id: uuid.UUID, event_id: uuid.UUID
) -> Event:
    return await event_crud.get_if_belongs_to_study(
        study_id, event_id, raise_exception_if_none=object_not_found("Ein Event", event_id)
    )


async def load_interview_in_study(
    interview_crud: InterviewCRUD,
    study_id: uuid.UUID,
    interview_id: uuid.UUID,
    event_id: Optional[uuid.UUID] = None,
) -> Interview:
    return await interview_crud.get_if_belongs_to_study(
        study_id,
        interview_id,
        event_id=event_id,
        raise_exception_if_none=object_not_found("Ein Interview", interview_id),
    )


async def load_intake_in_study(
    intake_crud: IntakeCRUD,
    study_id: uuid.UUID,
    intake_id: uuid.UUID,
    interview_id: Optional[uuid.UUID] = None,
) -> Intake:
    return await intake_crud.get_if_belongs_to_study(
        study_id,
        intake_id,
        interview_id=interview_id,
        raise_exception_if_none=object_not_found("Eine Einnahme", intake_id),
    )


async def load_export_job_in_study(
    worker_job_crud: WorkerJobCRUD, study_id: uuid.UUID, export_job_id: uuid.UUID
) -> WorkerJob:
    """An export job of this study. Other worker jobs (drug imports, exports of other
    studies) answer 404."""
    return await worker_job_crud.get_export_job_if_belongs_to_study(
        study_id,
        export_job_id,
        raise_exception_if_none=object_not_found("Ein Exportauftrag", export_job_id),
    )
