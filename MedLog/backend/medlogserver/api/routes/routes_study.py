from datetime import datetime, timedelta, timezone
from typing import Annotated, Sequence, List, Type, Optional

from fastapi import (
    Depends,
    Security,
    FastAPI,
    HTTPException,
    status,
    Query,
    Body,
    Form,
    Path,
    Response,
)
import uuid
from typing import Annotated

from fastapi import Depends, APIRouter
from sqlmodel import Field

from medlogserver.api.paginator import (
    QueryParamsInterface,
    PaginatedResponse,
    create_query_params_class,
    QueryParamsInterface,
)
from medlogserver.access.capabilities import Capability
from medlogserver.access.guards import (
    InHandlerCheck,
    RequireAnyStudy,
    RequireGlobal,
    RequireStudy,
    StudyGuard,
    in_handler,
)
from medlogserver.access.audit import audit_event_by_user
from medlogserver.access.loaders import load_study
from medlogserver.db.access_grant import AccessAuditEventCRUD
from medlogserver.access.context import AccessContext
from medlogserver.model.access_grant import AccessAuditEvent, AuditAction

from medlogserver.model.study import (
    Study,
    StudyApiRead,
    StudyUpdate,
    StudyCreate,
    StudyCreateAPI,
    StudyCloneAPI,
    ProbandExternalIdNormalization,
)
from medlogserver.db.study import NameOrKeyConflict, StudyCRUD
from medlogserver.db.interview import InterviewCRUD
from medlogserver.api.access_refusal_docs import access_denied_response
from medlogserver.api.base import HTTPErrorResponeRepresentation
from medlogserver.model._base_model import MedLogBaseModel
from medlogserver.api.proband_id import (
    assert_valid_proband_id_pattern,
    core_check_proband_id,
    ProbandIdValidationResult,
    ProbandIdPatternTestResult,
    STORED_PATTERN_BROKEN_ERROR_TEXT,
    STORED_PATTERN_UNSAFE_ERROR_TEXT,
    MAX_PROBAND_ID_LENGTH,
    MAX_PROBAND_ID_PATTERN_LENGTH,
)
from medlogserver.config import Config

config = Config()

from medlogserver.log import get_logger

log = get_logger()


fast_api_study_router: APIRouter = APIRouter()

StudyQueryParams: Type[QueryParamsInterface] = create_query_params_class(Study)


@fast_api_study_router.get(
    "/study",
    response_model=PaginatedResponse[StudyApiRead],
    description=f"List all studies the user has access too.",
)
async def list_studies(
    show_deactived: bool = Query(False),
    check: InHandlerCheck = Security(in_handler([Capability.STUDY_VIEW])),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
    pagination: QueryParamsInterface = Depends(StudyQueryParams),
) -> PaginatedResponse[StudyApiRead]:

    # Thought (Tim): the pagination is everything but scalable in this Endpoint, because we fetch all studies, check them for permissions and paginate that result.
    # better would be a pagination on database level.
    # But we can assume that there will never be an MedLog instance that will host more than a couple of studies.
    # so everything is fine...
    all_studies = await study_crud.list(show_deactivated=show_deactived)
    # A filter, not a gate: a caller without any visible study gets an empty list.
    check.mark_checked()
    allowed_studies: List[Study] = [
        study for study in all_studies if check.has_study(Capability.STUDY_VIEW, study.id)
    ]
    allowed_studies = pagination.order(allowed_studies)
    # `limit` is a page size, not an end index. A falsy limit means "no limit", matching
    # `QueryParamsInterface.append_to_query()`.
    offset = pagination.offset or 0
    pageinated_allowed_studies = allowed_studies[
        offset : offset + pagination.limit if pagination.limit else None
    ]
    # Enriched only after ordering and slicing, so a large study list does not pay for
    # pages it never returns. The enrichment is pure config lookup - no extra DB query.
    return PaginatedResponse[StudyApiRead](
        total_count=len(allowed_studies),
        offset=pagination.offset,
        count=len(pageinated_allowed_studies),
        items=[StudyApiRead.from_study(study) for study in pageinated_allowed_studies],
    )


def _name_or_key_conflict(display_name: Optional[str], key: Optional[str]) -> NameOrKeyConflict:
    return NameOrKeyConflict(
        name_taken=HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Eine Studie mit dem Namen „{display_name}“ gibt es bereits.",
        ),
        key_taken=HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Den Studienschlüssel „{key}“ hat bereits eine andere Studie "
                "(deaktivierte Studien zählen mit). Bitte einen anderen Schlüssel wählen."
            ),
        ),
    )


@fast_api_study_router.post(
    "/study",
    response_model=StudyApiRead,
    description=(
        "Create a new study. Needs the capability `study.create`. Creating a study whose "
        "`no_permissions` differs from the configured default needs `access.grant_global`. "
        "Without `key` the key is derived from the name. A taken name or key answers 409."
    ),
)
async def create_study(
    study: StudyCreateAPI,
    check: InHandlerCheck = Security(
        in_handler([Capability.STUDY_CREATE, Capability.ACCESS_GRANT_GLOBAL])
    ),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
) -> StudyApiRead:
    check.require_global(Capability.STUDY_CREATE)
    if study.no_permissions != config.APP_STUDY_PERMISSION_SYSTEM_DISABLED_BY_DEFAULT:
        # An open study gives every user data access: as far reaching as a global grant.
        check.require_global(Capability.ACCESS_GRANT_GLOBAL)
    # Reject a broken proband-ID regex up front so it can never be stored and later
    # break interview creation.
    assert_valid_proband_id_pattern(study.proband_external_id_pattern)
    study_create = StudyCreate(**study.model_dump(exclude_unset=True))
    new_study = await study_crud.create_with_audit_event(
        study_create,
        audit_event_by_user(check.context, AuditAction.STUDY_CREATED),
        conflicts=_name_or_key_conflict(study.display_name, study.key),
    )
    return StudyApiRead.from_study(new_study)


@fast_api_study_router.post(
    "/study/{study_id}/clone",
    response_model=StudyApiRead,
    summary="Clone the setup of an existing study into a new study",
    description=(
        "Create a new study that reuses the setup of an existing one. Copied are the "
        "study configuration (proband ID pattern, its error text, normalization and "
        "example, plus the 'no_permissions' flag) and the complete event structure "
        "(one new event per source event, keeping name, 'order_position', 'external_id', "
        "'event_type_mode' and 'event_type'). "
        "Only the new name and optionally a new `key` are supplied by the caller; without "
        "`key` it is derived from the new name, never copied from the source. "
        "**Not** copied: interviews, intakes and access grants - the clone starts empty and "
        "is only accessible to holders of instance or all-studies grants until access is "
        "granted. The clone is always active, even when the source study is deactivated. "
        "Needs `study.view` on the source study and `study.create`. Without "
        "`access.grant_global` the clone gets the configured default for `no_permissions` "
        "instead of the source's value."
    ),
    responses={
        status.HTTP_403_FORBIDDEN: access_denied_response(
            "Caller lacks `study.create` (reason `missing_capability`), or the API token does "
            "not cover it (`token_scope`)."
        ),
        status.HTTP_404_NOT_FOUND: {
            "model": HTTPErrorResponeRepresentation,
            "description": "No study with the given `study_id` exists, or the caller can not see it.",
        },
        status.HTTP_409_CONFLICT: {
            "model": HTTPErrorResponeRepresentation,
            "description": "A study with the requested `display_name` or `key` already exists.",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "model": HTTPErrorResponeRepresentation,
            "description": (
                "The source study's stored proband ID pattern is not (or no longer) valid "
                "and must be fixed in the source study before it can be cloned."
            ),
        },
    },
)
async def clone_study(
    study_id: Annotated[
        uuid.UUID, Path(description="ID of the study to clone (the template).")
    ],
    clone_request: Annotated[
        StudyCloneAPI, Body(description="Name and optionally key of the new study.")
    ],
    check: InHandlerCheck = Security(
        in_handler(
            [Capability.STUDY_VIEW, Capability.STUDY_CREATE, Capability.ACCESS_GRANT_GLOBAL]
        )
    ),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
) -> StudyApiRead:
    # study.view first: a source the caller can not see answers 404, not 403.
    check.require_study(Capability.STUDY_VIEW, study_id)
    check.require_global(Capability.STUDY_CREATE)
    # Deactivated studies stay clonable on purpose: an archived study is a perfectly
    # good template for the next one.
    source_study = await load_study(study_crud, study_id)
    no_permissions_of_clone = None
    if not check.has_global(Capability.ACCESS_GRANT_GLOBAL):
        no_permissions_of_clone = config.APP_STUDY_PERMISSION_SYSTEM_DISABLED_BY_DEFAULT

    # A pattern that passed validation when the source study was saved can be rejected by
    # today's rules (e.g. the backtracking screening added later). Refuse to carry such a
    # pattern into a new study instead of silently spreading it - same fail-closed stance
    # as create/update, just with an admin-facing hint at the actual source.
    try:
        assert_valid_proband_id_pattern(source_study.proband_external_id_pattern)
    except HTTPException as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "The proband ID validation pattern of the study to be cloned is not (or no "
                f"longer) valid, so it can not be cloned: {e.detail} "
                "Please fix the pattern in the source study first."
            ),
        )

    creation_event = audit_event_by_user(
        check.context,
        AuditAction.STUDY_CREATED,
        details={
            "cloned_from_study_id": str(source_study.id),
            "cloned_from_study_key": source_study.key,
        },
    )
    cloned_study = await study_crud.clone(
        source_study=source_study,
        new_display_name=clone_request.display_name,
        audit_event=creation_event,
        new_key=clone_request.key,
        conflicts=_name_or_key_conflict(clone_request.display_name, clone_request.key),
        no_permissions=no_permissions_of_clone,
    )
    return StudyApiRead.from_study(cloned_study)


def _changes(study_update: StudyUpdate, stored_study: Study, field: str) -> bool:
    return field in study_update.model_fields_set and getattr(study_update, field) != getattr(
        stored_study, field
    )


def _study_setting_events(
    context: AccessContext, stored_study: Study, study_update: StudyUpdate
) -> List[AccessAuditEvent]:
    """One audit event per audited setting the update really changes."""

    def event(action: str, **details) -> AccessAuditEvent:
        return audit_event_by_user(
            context,
            action,
            study_id=stored_study.id,
            details={"study_key": stored_study.key, **details},
        )

    events = []
    if _changes(study_update, stored_study, "key"):
        events.append(
            event(
                AuditAction.STUDY_KEY_CHANGED,
                old_key=stored_study.key,
                new_key=study_update.key,
            )
        )
    if _changes(study_update, stored_study, "no_permissions"):
        events.append(
            event(AuditAction.STUDY_OPEN_ACCESS_CHANGED, no_permissions=study_update.no_permissions)
        )
    if _changes(study_update, stored_study, "deactivated"):
        events.append(
            event(
                AuditAction.STUDY_DEACTIVATED
                if study_update.deactivated
                else AuditAction.STUDY_REACTIVATED
            )
        )
    return events


@fast_api_study_router.patch(
    "/study/{study_id}",
    response_model=StudyApiRead,
    description=(
        "Update existing study. Needs `study.configure`, also on a deactivated study (that "
        "is how it is reactivated). Changing `no_permissions` additionally needs "
        "`study.open_access`. Changing `key` needs `access.grant_global` and "
        "`confirm_key_change=true`; resending the current key needs neither."
    ),
)
async def update_study(
    study_id: Annotated[uuid.UUID, Path()],
    study: Annotated[
        StudyUpdate, Body(description="The study object with updated data")
    ],
    confirm_normalization_change: Annotated[
        bool,
        Query(
            description=(
                "Must be set to true to change 'proband_external_id_normalization' on a "
                "study that already has interviews. Changing the normalization re-folds how "
                "proband IDs are matched, which can silently merge or split existing probands "
                "in lookups. Without this flag such a change is rejected with 409."
            )
        ),
    ] = False,
    confirm_key_change: Annotated[
        bool,
        Query(
            description=(
                "Must be set to true to change `key`. Configuration that references the old "
                "key (such as the OpenID Connect study mapping) stops matching the study. "
                "Without this flag a key change is rejected with 409."
            )
        ),
    ] = False,
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
    interview_crud: InterviewCRUD = Depends(InterviewCRUD.get_crud),
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
    check: InHandlerCheck = Security(
        in_handler(
            [
                Capability.STUDY_CONFIGURE,
                Capability.STUDY_OPEN_ACCESS,
                Capability.ACCESS_GRANT_GLOBAL,
            ]
        )
    ),
) -> StudyApiRead:
    check.require_study(Capability.STUDY_CONFIGURE, study_id)
    stored_study = await load_study(study_crud, study_id)
    if _changes(study, stored_study, "key"):
        # Mappings and provisioning find the study by its key: changing it is as far
        # reaching as a global grant.
        check.require_global(Capability.ACCESS_GRANT_GLOBAL)
        if not confirm_key_change:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": (
                        "Konfiguration, die den bisherigen Studienschlüssel nennt (etwa die "
                        "Zuordnung von Gruppen des Identity Providers), findet die Studie "
                        "danach nicht mehr. Zum Bestätigen erneut mit "
                        "'confirm_key_change=true' senden."
                    ),
                    "current_key": stored_study.key,
                    "requested_key": study.key,
                },
            )
    if _changes(study, stored_study, "no_permissions"):
        # Compared with the stored value: a full object PATCH that resends the current
        # value must not need the right to open the study.
        check.require_study(Capability.STUDY_OPEN_ACCESS, study_id)
    assert_valid_proband_id_pattern(study.proband_external_id_pattern)

    # Guard (issue #318, item 5): changing the normalization rule on a study that already
    # has interviews re-folds how proband IDs are matched, which can silently merge two
    # distinct probands (e.g. under uppercase) or split one apart. Refuse such a change
    # unless the admin explicitly confirms it and report how many interviews are affected.
    if (
        "proband_external_id_normalization" in study.model_fields_set
        and study.proband_external_id_normalization
        != stored_study.proband_external_id_normalization
        and not confirm_normalization_change
    ):
        existing_interviews = await interview_crud.list(filter_study_id=study_id)
        if len(existing_interviews) > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": (
                        "Changing 'proband_external_id_normalization' on a study that "
                        "already has interviews can silently merge or split probands in "
                        "lookups. Re-submit with query parameter "
                        "'confirm_normalization_change=true' to proceed."
                    ),
                    "affected_interview_count": len(existing_interviews),
                    "current_normalization": stored_study.proband_external_id_normalization.value,
                    "requested_normalization": study.proband_external_id_normalization.value,
                },
            )

    for event in _study_setting_events(check.context, stored_study, study):
        audit_crud.add_to_transaction(event)
    return StudyApiRead.from_study(
        await study_crud.update_unless_name_or_key_taken(
            study_id, study, _name_or_key_conflict(study.display_name, study.key)
        )
    )


@fast_api_study_router.post(
    "/study/{study_id}/proband-external-id/validate",
    response_model=ProbandIdValidationResult,
    description=(
        "Validate a proband external ID against this study's configured pattern and "
        "normalization, without creating anything. Backs the frontend pre-submit check and the "
        "study-configuration test field. The backend stays authoritative on interview creation. "
        "Returns the normalized value and, if invalid, the study's human-readable error text."
    ),
)
async def validate_proband_external_id(
    proband_external_id: Annotated[
        str, Body(embed=True, max_length=MAX_PROBAND_ID_LENGTH)
    ],
    guard: StudyGuard = Security(RequireStudy(Capability.STUDY_VIEW)),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
) -> ProbandIdValidationResult:
    study = await load_study(study_crud, guard.study_id)
    result = core_check_proband_id(
        study.proband_external_id_pattern,
        study.proband_external_id_normalization,
        study.proband_external_id_pattern_error_text,
        proband_external_id,
    )
    # Fail-closed messaging for a *saved* study: never surface the raw regex error, and map
    # a broken / unsafe stored pattern to the admin-facing texts (item 6).
    if not result.pattern_compiles:
        valid, error_text = False, STORED_PATTERN_BROKEN_ERROR_TEXT
    elif not result.pattern_safe:
        valid, error_text = False, STORED_PATTERN_UNSAFE_ERROR_TEXT
    else:
        valid, error_text = result.valid, result.error_text
    return ProbandIdValidationResult(
        valid=valid,
        normalized_proband_external_id=result.normalized,
        error_text=error_text,
        pattern_compiles=result.pattern_compiles,
        pattern_safe=result.pattern_safe,
        proband_external_id_example=study.proband_external_id_example,
    )


class ProbandIdPatternTestRequest(MedLogBaseModel):
    """Body of the stateless 'test this pattern' endpoint.

    ``pattern`` and ``sample`` are caller-supplied and fed straight into a regex match, so
    both carry hard length caps (item 6): they bound the input feeding the matcher. The
    pattern is additionally screened for catastrophic-backtracking shapes inside
    ``core_check_proband_id`` before any match runs.
    """

    pattern: Optional[str] = Field(
        default=None, max_length=MAX_PROBAND_ID_PATTERN_LENGTH
    )
    normalization: ProbandExternalIdNormalization = (
        ProbandExternalIdNormalization.NONE
    )
    sample: str = Field(max_length=MAX_PROBAND_ID_LENGTH)


@fast_api_study_router.post(
    "/proband-external-id/validate-pattern",
    response_model=ProbandIdPatternTestResult,
    description=(
        "Stateless helper for the study-configuration UI: validate a 'sample' proband ID "
        "against an *unsaved* 'pattern' + 'normalization', so a live test field can be "
        "offered before the study is saved. Touches no database. Returns whether the sample "
        "is valid, the normalized sample actually tested, an error text, "
        "'pattern_compiles' (false when the entered regex does not compile) and "
        "'pattern_safe' (false when the regex compiles but is rejected as prone to "
        "catastrophic backtracking). "
        "Needs `study.configure` on at least one study."
    ),
    dependencies=[Security(RequireAnyStudy(Capability.STUDY_CONFIGURE))],
)
async def validate_proband_external_id_pattern(
    body: Annotated[ProbandIdPatternTestRequest, Body()],
) -> ProbandIdPatternTestResult:
    # Stateless by design: no study is loaded and nothing is persisted. The pattern here is
    # *caller-supplied* (unlike the interview / saved-study paths where it is admin-authored
    # and screened at save time), so this is the sharpest ReDoS surface. Two controls apply:
    #   1. Authorization is restricted to whoever configures studies (item 6 / least
    #      privilege) instead of any authenticated user, shrinking the attacker set for the
    #      one path where the caller brings their own regex.
    #   2. core_check_proband_id enforces the pattern length cap + nested-unbounded-quantifier
    #      rejection *before* any match runs, and the request model caps pattern/sample length.
    result = core_check_proband_id(
        pattern=body.pattern,
        normalization=body.normalization,
        configured_error_text=None,
        raw_proband_external_id=body.sample,
    )
    return ProbandIdPatternTestResult(
        valid=result.valid,
        normalized_sample=result.normalized,
        error_text=result.error_text,
        pattern_compiles=result.pattern_compiles,
        pattern_safe=result.pattern_safe,
    )


@fast_api_study_router.delete(
    "/study/{study_id}",
    description=f"Delete existing study - Not Yet Implented",
    response_class=Response,
    status_code=204,
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": None},
    },
    dependencies=[Security(RequireGlobal(Capability.SYSTEM_MANAGE))],
)
async def delete_study(
    study_id: Annotated[str, Path()],
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
):
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="Deleting a study is not yet implented",
    )
    # not implemented. Do we need that? For a multi study instance propably.
    # That would be a whole process -> delete permissions, events,interviews, intakes. More something for a background task.
    # "a mark for deletion" property and a grace period of one day. or an validation by email  would make sense to prevent accidentaly deletion.
    return await study_crud.delete(study_id=study_id)
