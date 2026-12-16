from typing import Annotated, Sequence, List, Type, Optional, Literal
import json
import pathlib
from datetime import datetime, timedelta, timezone
import uuid
from pydantic import BaseModel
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
from fastapi.responses import FileResponse

import enum
from fastapi import Depends, APIRouter
from medlogserver.worker.tasks import Tasks
from medlogserver.access.audit import audit_event_by_user
from medlogserver.access.capabilities import Capability
from medlogserver.access.guards import RequireStudy, StudyGuard, login_only
from medlogserver.access.loaders import get_study_of_path, load_export_job_in_study
from medlogserver.model.study import Study

from medlogserver.model.worker_job import WorkerJobCreate, WorkerJob, WorkerJobState
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.db.access_grant import AccessAuditEventCRUD
from medlogserver.model.access_grant import AuditAction

from medlogserver.config import Config
from medlogserver.utils import sanitize_string, http_exception_to_resp_desc
from medlogserver.db.export_schema import ExportSchemaCRUD
from medlogserver.model.export_schema import ExportSchemaFormat
from medlogserver.api.paginator import (
    PaginatedResponse,
    create_query_params_class,
    QueryParamsInterface,
)

config = Config()

from medlogserver.log import get_logger

log = get_logger()


fast_api_export_router: APIRouter = APIRouter()


exception_export_job_not_finished = HTTPException(
    status_code=status.HTTP_425_TOO_EARLY,
    detail="Export job is not finished yet. Try again later.",
)


exception_export_file_missing = HTTPException(
    status_code=status.HTTP_404_NOT_FOUND,
    detail="Die Exportdatei ist nicht mehr vorhanden. Bitte erstellen Sie einen neuen Export.",
)


exception_export_schema_no_drug_dataset = HTTPException(
    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    detail="The export schema is not available yet: no drug dataset is active. It is built after the first drug data import.",
    headers={"Retry-After": "300"},
)

exception_export_schema_not_built = HTTPException(
    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    detail="The export schema is not built yet. It is built by a background job on startup and after every drug data import. Try again in a few minutes.",
    headers={"Retry-After": "60"},
)


class ExportJob(BaseModel):
    export_id: uuid.UUID
    state: WorkerJobState
    download_file_path: Optional[str] = None
    created_at: datetime
    error: Optional[str] = None
    export_format: Literal["csv", "json"] = None

    @classmethod
    def from_worker_job(cls, job: WorkerJob):
        export_job = ExportJob(
            export_id=job.id,
            state=job.get_state(),
            created_at=job.created_at,
            export_format=job.task_params["format_"],
        )
        if job.get_state() == WorkerJobState.SUCCESS:
            export_job.download_file_path = (
                f"/api/study/{job.task_params['study_id']}/export/{job.id}/download"
            )
        return export_job


ExportJobQueryParams: Type[QueryParamsInterface] = create_query_params_class(
    ExportJob, default_order_by_attr="created_at"
)


@fast_api_export_router.get(
    "/study/{study_id}/export",
    response_model=PaginatedResponse[ExportJob],
    description=(
        "List the export jobs of the study. Everyone with `export.run` on the study sees all "
        "export jobs of the study, not only the own ones."
    ),
)
async def list_export_jobs(
    study_id: uuid.UUID,
    filter_job_state: Optional[WorkerJobState] = Query(None),
    guard: StudyGuard = Security(RequireStudy(Capability.EXPORT_RUN)),
    worker_job_crud: WorkerJobCRUD = Depends(WorkerJobCRUD.get_crud),
    pagination: QueryParamsInterface = Depends(ExportJobQueryParams),
) -> PaginatedResponse[ExportJob]:
    result_items = await worker_job_crud.list(
        filter_tags=["export", str(study_id)],
        filter_job_state=filter_job_state,
        pagination=pagination,
    )
    total_count = await worker_job_crud.count(
        filter_tags=["export", str(study_id)],
        filter_job_state=filter_job_state,
    )
    export_jobs: List[ExportJob] = []
    for job in result_items:
        export_jobs.append(ExportJob.from_worker_job(job))
    return PaginatedResponse(
        total_count=total_count,
        offset=pagination.offset,
        count=len(export_jobs),
        items=export_jobs,
    )


@fast_api_export_router.post(
    "/study/{study_id}/export",
    response_model=ExportJob,
    description=f"Create a new export job. This will start a process in the background, which creates a export file. With the ID of the response model (ExportJob) you can query the state and later download the result files.",
)
async def create_export(
    study_id: uuid.UUID,
    format: Annotated[Literal["csv", "json"], Query()] = "csv",
    guard: StudyGuard = Security(RequireStudy(Capability.EXPORT_RUN)),
    study: Study = Depends(get_study_of_path),
    worker_job_crud: WorkerJobCRUD = Depends(WorkerJobCRUD.get_crud),
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
) -> ExportJob:
    job_id = uuid.uuid4()
    system_job = WorkerJobCreate(
        id=job_id,
        user_id=guard.user.id,
        task_name=Tasks(Tasks.EXPORT_STUDY_INTAKES).name,
        task_params={
            "study_id": str(study_id),
            "format_": format,
        },
        tags=["export", str(study_id)],
    )
    audit_crud.add_to_transaction(
        audit_event_by_user(
            guard.context,
            AuditAction.EXPORT_CREATED,
            study_id=study_id,
            details={"export_job_id": str(job_id), "format": format, "study_key": study.key},
        )
    )
    system_job = await worker_job_crud.create(system_job)
    return ExportJob.from_worker_job(system_job)


@fast_api_export_router.get(
    "/study/{study_id}/export/{export_job_id}",
    response_model=ExportJob,
    description=(
        "Get an export job of the study, to read its state or result download path. "
        "Answers `404` for a job of another study and for worker jobs that are no export."
    ),
)
async def get_export(
    export_job_id: uuid.UUID,
    study_id: uuid.UUID,
    guard: StudyGuard = Security(RequireStudy(Capability.EXPORT_RUN)),
    worker_job_crud: WorkerJobCRUD = Depends(WorkerJobCRUD.get_crud),
) -> ExportJob:
    worker_job = await load_export_job_in_study(worker_job_crud, study_id, export_job_id)
    return ExportJob.from_worker_job(worker_job)


@fast_api_export_router.get(
    "/study/{study_id}/export/{export_job_id}/download",
    response_class=FileResponse,
    description=(
        "Download the export file. The job must be in state `SUCCESS`. Answers `404` for a "
        "job of another study, for worker jobs that are no export and when the export file "
        "was cleaned up. Every download is recorded in the audit log."
    ),
    responses={
        **http_exception_to_resp_desc(exception_export_job_not_finished),
    },
)
async def download_export(
    export_job_id: uuid.UUID,
    study_id: uuid.UUID,
    guard: StudyGuard = Security(RequireStudy(Capability.EXPORT_RUN)),
    # Loads deactivated studies too: their exports stay downloadable (issue #353).
    study: Study = Depends(get_study_of_path),
    worker_job_crud: WorkerJobCRUD = Depends(WorkerJobCRUD.get_crud),
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
) -> FileResponse:
    worker_job = await load_export_job_in_study(worker_job_crud, study_id, export_job_id)
    export_job = ExportJob.from_worker_job(worker_job)
    if export_job.download_file_path is None:
        raise HTTPException(
            status_code=status.HTTP_425_TOO_EARLY,
            detail="Export job is not finished.",
        )
    # The export cache can be cleaned up while the job still says SUCCESS. FileResponse
    # only notices that when it sends the file, after the event below is stored, so a
    # download that can not happen would be recorded.
    if not pathlib.Path(worker_job.last_result).is_file():
        raise exception_export_file_missing
    media_type = (
        "text/csv" if worker_job.task_params["format_"] == "csv" else "application/json"
    )
    # Every download leaves a trace: the file is only served once its event is stored.
    await audit_crud.append(
        audit_event_by_user(
            guard.context,
            AuditAction.EXPORT_DOWNLOADED,
            study_id=study_id,
            details={"export_job_id": str(export_job_id), "study_key": study.key},
        )
    )
    filename = f"""medlog_export_{sanitize_string(study.display_name, replace_space_with="-")}_{worker_job.run_started_at.strftime("%S-%M-%H_%d-%m-%Y")}.{worker_job.task_params["format_"]}"""
    # headers = {"Content-Disposition": f'''attachment; filename="{filename}"'''}
    # headers["Content-Type"] = media_type
    return FileResponse(
        path=worker_job.last_result,
        # headers=headers,
        filename=filename,
        media_type=media_type,
    )


EXPORT_SCHEMA_MEDIA_TYPES = {
    ExportSchemaFormat.JSON: "application/schema+json",
    ExportSchemaFormat.CSV: "application/json",
}


@fast_api_export_router.get(
    "/export/schema/{export_format}",
    response_class=Response,
    dependencies=[Security(login_only)],
    description=(
        "Download the schema of the study export in format `export_format`: a "
        "[JSON Schema](https://json-schema.org/) for the JSON export, a "
        "[Frictionless Table Schema](https://datapackage.org/standard/table-schema/) "
        "for the CSV export. The schema describes every column/attribute an export "
        "of this installation can have, for the running MedLog version and the "
        "active drug dataset version. It is built by a background job on startup and "
        "after every drug data import, until then the endpoint returns `503`."
    ),
    responses={
        200: {
            "content": {
                media_type: {"schema": {"type": "object"}}
                for media_type in dict.fromkeys(EXPORT_SCHEMA_MEDIA_TYPES.values())
            },
            "description": "The schema.",
        },
        **http_exception_to_resp_desc(exception_export_schema_not_built),
    },
)
async def download_export_schema(
    export_format: ExportSchemaFormat,
    export_schema_crud: ExportSchemaCRUD = Depends(ExportSchemaCRUD.get_crud),
) -> Response:
    from medlogserver.worker.tasks.export_schema_build import (
        get_active_drug_dataset,
        medlog_version,
    )

    drug_dataset = await get_active_drug_dataset()
    if drug_dataset is None:
        raise exception_export_schema_no_drug_dataset
    export_schema = await export_schema_crud.get(
        medlog_version=medlog_version(),
        drug_dataset_version=drug_dataset.dataset_version,
        format_=export_format,
        raise_exception_if_none=exception_export_schema_not_built,
    )
    filename = (
        f"medlog_export_schema_{export_format.value}_"
        f"{sanitize_string(drug_dataset.dataset_version)}"
    )
    return Response(
        content=json.dumps(export_schema.content, indent=2, ensure_ascii=False),
        media_type=EXPORT_SCHEMA_MEDIA_TYPES[export_format],
        headers={"Content-Disposition": f'attachment; filename="{filename}.json"'},
    )
