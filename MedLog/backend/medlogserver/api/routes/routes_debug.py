from typing import Annotated, Sequence, List, Type, Optional
from datetime import datetime, timedelta, timezone
from pydantic.json_schema import SkipJsonSchema
from uuid import UUID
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

from medlogserver.api.auth.security import (
    get_current_user,
)
from fastapi import Depends, APIRouter
from medlogserver.access.capabilities import Capability
from medlogserver.access.guards import RequireGlobal




from medlogserver.model.app_version import AppVersion
from medlogserver.api.access_refusal_docs import access_denied_or_plain_error_response
from medlogserver.api.paginator import (
    PaginatedResponse,
    create_query_params_class,
    QueryParamsInterface,
)
from medlogserver.db.drug_data.importers._base import DrugDataSetImporterBase
from medlogserver.db.drug_data.importers import DRUG_IMPORTERS
from medlogserver.model.worker_job import WorkerJob
from medlogserver.db.worker_job import WorkerJobCRUD, Tasks, WorkerJobState
from medlogserver.config import Config
from medlogserver.log import get_logger

config = Config()
log = get_logger()

drug_importer_class: Type[DrugDataSetImporterBase] = DRUG_IMPORTERS[
    config.DRUG_IMPORTER_PLUGIN
]

fast_api_debug_router: APIRouter = APIRouter()


@fast_api_debug_router.get(
    "/debug/worker/job",
    response_model=List[WorkerJob],
    dependencies=[Security(RequireGlobal(Capability.SYSTEM_MANAGE))],
    description="List all background worker jobs that are registered in the database. DZDMedLog server must be set to `LOG_LEVEL=DEBUG` for this endpoint to work. Also user must be admin.",
    responses={
        status.HTTP_403_FORBIDDEN: access_denied_or_plain_error_response(
            "Caller lacks `system.manage` (reason `missing_capability`), the API token does "
            "not cover it (`token_scope`), or the server does not run with `LOG_LEVEL=DEBUG` "
            "(only `detail`)."
        ),
    },
)
async def list_all_worker_jobs(
    filter_tags: Annotated[
        List[str] | SkipJsonSchema[None], Query()
    ] = None,  # List of string is broken in the api browser. There seems to be a fix (https://github.com/fastapi/fastapi/discussions/11494) with `SkipJsonSchema`but it does not work in this case
    filter_user_id: Optional[UUID] = None,
    filter_job_state: Optional[WorkerJobState] = None,
    filter_intervalled_job: Optional[bool] = None,
    filter_task: Optional[Tasks | str] = None,
    drug_dataset_version_crud: WorkerJobCRUD = Depends(WorkerJobCRUD.get_crud),
) -> List[WorkerJob]:
    if config.LOG_LEVEL != "DEBUG":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Job is listing of server-worker only enabled in DEBUG mode.",
        )
    return list(
        await drug_dataset_version_crud.list(
            filter_user_id=filter_user_id,
            filter_intervalled_job=filter_intervalled_job,
            filter_tags=filter_tags,
            filter_job_state=filter_job_state,
            filter_task=filter_task,
        )
    )
