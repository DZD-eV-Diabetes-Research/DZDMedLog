from datetime import datetime, timedelta, timezone
from typing import Annotated, Sequence, List, NoReturn, Optional
import uuid
from fastapi import (
    Depends,
    Security,
    HTTPException,
    status,
    Query,
    Body,
    Form,
    Path,
    Response,
)

from fastapi.responses import JSONResponse

from fastapi import Depends, APIRouter


from medlogserver.access.capabilities import Capability
from medlogserver.access.guards import InHandlerCheck, RequireStudy, StudyGuard, in_handler
from medlogserver.access.loaders import (
    get_study_of_path,
    load_event_in_study,
    load_interview_in_study,
)
from medlogserver.access.ownership import assert_can_delete_interview
from medlogserver.db.user import UserCRUD
from medlogserver.model.study import Study

from medlogserver.config import Config
from medlogserver.model.interview import (
    Interview,
    InterviewCreate,
    InterviewUpdate,
    InterviewUpdateAPI,
    InterviewCreateAPI,
    InterviewRead,
    interview_self_delete_until,
)
from medlogserver.model._base_model import get_now_datetime_witout_timezone

from medlogserver.db.interview import InterviewCRUD
from medlogserver.db.intake import IntakeCRUD
from medlogserver.model.event import Event, resolve_interview_event_type
from medlogserver.db.event import EventCRUD
from medlogserver.api.base import HTTPMessage, HTTPErrorResponeRepresentation
from medlogserver.api.proband_id import normalize_and_validate_proband_id

config = Config()

from medlogserver.log import get_logger

log = get_logger()


fast_api_interview_router: APIRouter = APIRouter()


def _resolve_event_type_or_422(
    event: Event, requested_event_type: Optional[str], stored_event_type: Optional[str]
) -> Optional[str]:
    try:
        return resolve_interview_event_type(
            event, requested_event_type, stored_event_type
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)
        )


_event_type_error_response = {
    "model": HTTPErrorResponeRepresentation,
    "description": "`event_type` does not fit the `event_type_mode` of the event, see `event_type`.",
}


@fast_api_interview_router.get(
    "/study/{study_id}/interview",
    response_model=List[InterviewRead],
    description=f"List all interviews of one study.",
)
async def list_all_interviews_of_study(
    guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ)),
    study: Study = Depends(get_study_of_path),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
) -> List[Interview]:
    return await interview_crud.list(filter_study_id=study.id)


@fast_api_interview_router.get(
    "/study/{study_id}/event/{event_id}/interview",
    response_model=List[InterviewRead],
    description=f"List all interviews of an event.",
)
async def list_interviews_by_study_event(
    event_id: Annotated[uuid.UUID, Path()],
    guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ)),
    event_crud: EventCRUD = Depends(EventCRUD.get_crud),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
) -> List[Interview]:
    await load_event_in_study(event_crud, guard.study_id, event_id)
    return await interview_crud.list(filter_event_id=event_id, filter_study_id=guard.study_id)


@fast_api_interview_router.get(
    "/study/{study_id}/event/{event_id}/interview/{interview_id}",
    response_model=InterviewRead,
    description=f"Get a certain interview by its id.",
)
async def get_interview(
    event_id: Annotated[uuid.UUID, Path()],
    interview_id: Annotated[uuid.UUID, Path()],
    guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ)),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
) -> Interview:
    return await load_interview_in_study(
        interview_crud, guard.study_id, interview_id, event_id=event_id
    )


@fast_api_interview_router.get(
    "/study/{study_id}/proband/{proband_id}/interview",
    response_model=List[InterviewRead],
    description=f"List all interviews of one proband.",
)
async def list_interviews_of_proband(
    proband_id: Annotated[str, Path()],
    guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ)),
    study: Study = Depends(get_study_of_path),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
) -> List[Interview]:
    return await interview_crud.list(
        filter_proband_external_id=proband_id,
        filter_study_id=study.id,
        proband_external_id_normalization=study.proband_external_id_normalization,
    )


@fast_api_interview_router.get(
    "/study/{study_id}/proband/{proband_id}/interview/last",
    response_model=Optional[InterviewRead],
    description=f"Get the last completed interview of proband.",
    responses={
        status.HTTP_204_NO_CONTENT: {
            "description": "No interview exists yet.",
            "headers": {
                "X-Reason": {
                    "description": "Reason why no content was returned",
                    "schema": {"type": "string", "example": "No interview exist yet"},
                }
            },
        }
    },
)
async def get_last_completed_interview(
    proband_id: Annotated[str, Path()],
    guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ)),
    study: Study = Depends(get_study_of_path),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
) -> Optional[Interview]:
    interview = await interview_crud.get_last_by_proband(
        study_id=study.id,
        proband_external_id=proband_id,
        completed=True,
        proband_external_id_normalization=study.proband_external_id_normalization,
    )
    if interview is None:
        # https://fastapi.tiangolo.com/advanced/additional-responses/#additional-response-with-model
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            content=None,
            headers={"X-Reason": "No interview exist yet"},
        )
    return interview


@fast_api_interview_router.get(
    "/study/{study_id}/proband/{proband_id}/interview/current",
    response_model=Optional[InterviewRead],
    description=f"Get the latest non completed interview of proband.",
    responses={
        status.HTTP_204_NO_CONTENT: {
            "description": "No interview exists yet.",
            "headers": {
                "X-Reason": {
                    "description": "Reason why no content was returned",
                    "schema": {"type": "string", "example": "No interview exist yet"},
                }
            },
        }
    },
)
async def get_last_non_completed_interview(
    proband_id: Annotated[str, Path()],
    guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ)),
    study: Study = Depends(get_study_of_path),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
) -> Optional[Interview]:
    interview = await interview_crud.get_last_by_proband(
        study_id=study.id,
        proband_external_id=proband_id,
        completed=False,
        proband_external_id_normalization=study.proband_external_id_normalization,
    )
    if interview is None:
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            content=None,
            headers={"X-Reason": "No interview exist yet"},
        )

    return interview


@fast_api_interview_router.post(
    "/study/{study_id}/event/{event_id}/interview",
    response_model=InterviewRead,
    description=f"Create new interview. At the moment there is artificial restriction that only allows for one interview per proband per event. See https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues/127 and https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues/130",
    responses={status.HTTP_422_UNPROCESSABLE_ENTITY: _event_type_error_response},
)
async def create_interview(
    interview: Annotated[InterviewCreateAPI, Body()],
    event_id: Annotated[uuid.UUID, Path()],
    guard: StudyGuard = Security(RequireStudy(Capability.DATA_WRITE)),
    study: Study = Depends(get_study_of_path),
    event_crud: EventCRUD = Depends(EventCRUD.get_crud),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
) -> Interview:
    event: Event = await load_event_in_study(event_crud, guard.study_id, event_id)

    # Backend is authoritative: normalize the proband ID per the study rule and validate it
    # against the study's configured pattern. Raises HTTP 422 (with the study error text) on
    # mismatch. The returned value is the canonical/normalized ID used for lookup and storage.
    interview.proband_external_id = normalize_and_validate_proband_id(
        study, interview.proband_external_id
    )

    # https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues/127
    # We want to prevent having more than one interview per event for now as the webclient does not support it
    # this can be removed once https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues/130 is closed
    existing_interview = await interview_crud.list(
        filter_event_id=event_id,
        filter_proband_external_id=interview.proband_external_id,
        proband_external_id_normalization=study.proband_external_id_normalization,
    )
    if len(existing_interview) != 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only one interview per event per proband allowed at the moment. See https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues/127",
        )
    # /127

    interview.event_type = _resolve_event_type_or_422(
        event, interview.event_type, stored_event_type=None
    )
    interview_create = InterviewCreate(
        event_id=event.id,
        interviewer_user_id=guard.user.id,
        **interview.model_dump(exclude_unset=True),
    )
    # create_interview_.event_id = event_id
    return await interview_crud.create(interview_create)


@fast_api_interview_router.patch(
    "/study/{study_id}/event/{event_id}/interview/{interview_id}",
    response_model=InterviewRead,
    description=(
        "Update existing interview. "
        "`proband_has_taken_meds` can only be changed to `false` while the interview has no intakes."
    ),
    responses={
        status.HTTP_409_CONFLICT: {
            "model": HTTPErrorResponeRepresentation,
            "description": "`proband_has_taken_meds` was changed to `false`, but the interview has intakes.",
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: _event_type_error_response,
    },
)
async def update_interview(
    interview_id: uuid.UUID,
    event_id: uuid.UUID,
    interview_update: InterviewUpdateAPI,
    guard: StudyGuard = Security(RequireStudy(Capability.DATA_WRITE)),
    event_crud: EventCRUD = Depends(EventCRUD.get_crud),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
    intake_crud: IntakeCRUD = Depends(IntakeCRUD.get_crud),
) -> Interview:
    event: Event = await load_event_in_study(event_crud, guard.study_id, event_id)
    interview_from_db: Interview = await load_interview_in_study(
        interview_crud, guard.study_id, interview_id, event_id=event_id
    )
    # "No meds taken" contradicts existing intakes (issue #409). Adding an intake does
    # the reverse and switches the answer to true (issue #404).
    if (
        interview_update.proband_has_taken_meds is False
        # Leave an unchanged value alone: interviews from before #404 can have intakes
        # and "no meds taken", and editing another field must not fail on that.
        and interview_from_db.proband_has_taken_meds is not False
        and await intake_crud.interview_has_intakes(interview_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The interview has intakes, so 'proband_has_taken_meds' cannot be set to false. "
                "Delete the intakes first."
            ),
        )
    # Also fills in the type of an interview created before the event got a "fixed" or
    # "default" event type, and asks for one under "required_choice".
    event_type = _resolve_event_type_or_422(
        event, interview_update.event_type, interview_from_db.event_type
    )
    # An explicit `null` keeps the stored type instead of clearing it.
    if (
        "event_type" in interview_update.model_fields_set
        or event_type != interview_from_db.event_type
    ):
        interview_update.event_type = event_type
    return await interview_crud.update(update_obj=interview_update, id_=interview_id)


@fast_api_interview_router.delete(
    "/study/{study_id}/event/{event_id}/interview/{interview_id}",
    summary="Delete an interview",
    response_class=Response,
    status_code=204,
    responses={
        status.HTTP_204_NO_CONTENT: {
            "description": "Interview (and, when deleted by a study admin, all its intakes) deleted successfully.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "model": HTTPErrorResponeRepresentation,
            "description": "Not authenticated.",
        },
        status.HTTP_403_FORBIDDEN: {
            "model": HTTPErrorResponeRepresentation,
            "description": (
                "Caller holds neither `data.manage` nor `data.write` on this study (reason "
                "`missing_capability`), the study is deactivated (`study_deactivated`), the "
                "caller did not create this interview (`ownership`, the message names the "
                "interviewer who created it), or the self-delete window "
                "(`self_delete_until_utc`) has passed (`window_expired`)."
            ),
        },
        status.HTTP_404_NOT_FOUND: {
            "model": HTTPErrorResponeRepresentation,
            "description": "No interview with the given `interview_id` exists within this study and event.",
        },
        status.HTTP_409_CONFLICT: {
            "model": HTTPErrorResponeRepresentation,
            "description": (
                "Caller is the interviewer who created the interview, but it has intakes "
                "(reason `has_intakes`). Delete the intakes first, or ask someone with "
                "`data.manage`."
            ),
        },
    },
)
async def delete_interview(
    interview_id: Annotated[uuid.UUID, Path(description="ID of the interview to delete.")],
    event_id: Annotated[uuid.UUID, Path(description="ID of the event the interview belongs to.")],
    study_id: Annotated[uuid.UUID, Path()],
    check: InHandlerCheck = Security(
        in_handler([Capability.DATA_WRITE, Capability.DATA_MANAGE])
    ),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
    intake_crud: IntakeCRUD = Depends(IntakeCRUD.get_crud),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
) -> None:
    """
    Delete an interview.

    **Holders of `data.manage`** (study admin, admin) can delete any interview at any time.
    Its intake records are deleted with it (cascade delete).

    **The interviewer who created the interview** (`data.write`) can delete it only

    * while it has no intakes (`409` otherwise), and
    * within `INTERVIEW_SELF_DELETE_WINDOW_HOURS` hours after it was entered into MedLog
      (`created_at`, not the interview date). The interview's `self_delete_until_utc`
      shows the end of that window (`403` afterwards).

    Other interviewers get a `403` whose message names the interviewer who created the
    interview (display name), so they know whom to ask. Deleting an interview does not delete the parent event.
    """
    # Checked before the interview is loaded: without either right the caller learns
    # nothing about which interviews exist.
    study_access = check.require_study_one_of(
        [Capability.DATA_WRITE, Capability.DATA_MANAGE], study_id
    )
    interview = await load_interview_in_study(
        interview_crud, study_id, interview_id, event_id=event_id
    )
    user_id = check.context.user_id
    creator_display_name = None
    if interview.interviewer_user_id != user_id:
        # Name the creator so the caller knows whom to ask (issue #419). A deactivated
        # creator is still named.
        creator = await user_crud.get(interview.interviewer_user_id, show_deactivated=True)
        creator_display_name = creator.display_name if creator else None
    assert_can_delete_interview(
        study_access,
        user_id=user_id,
        interviewer_user_id=interview.interviewer_user_id,
        self_delete_until=interview_self_delete_until(interview.created_at),
        has_intakes=await intake_crud.interview_has_intakes(interview_id),
        now=get_now_datetime_witout_timezone(),
        creator_display_name=creator_display_name,
        study_name=check.context.study_name(study_id),
    )
    await intake_crud.delete_by_interview_id(interview_id)
    await interview_crud.delete(
        id_=interview_id,
        raise_exception_if_not_exists=HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No interview with id '{interview_id}'",
        ),
    )
