from typing import Annotated, Sequence, List, Type
from datetime import datetime, timedelta, timezone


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
from medlogserver.access.guards import login_only, public


from medlogserver.db.user import User


from medlogserver.config import Config
from medlogserver.db.user import UserCRUD
from medlogserver.model.healthcheck import HealthCheck, HealthCheckReport
from medlogserver.db.healthcheck import HealthcheckRead
from medlogserver.api.paginator import (
    PaginatedResponse,
    create_query_params_class,
    QueryParamsInterface,
)

config = Config()

from medlogserver.log import get_logger

log = get_logger()


fast_api_healthcheck_router: APIRouter = APIRouter()


@fast_api_healthcheck_router.get(
    "/health",
    dependencies=[Security(public)],
    response_model=HealthCheck,
    description=f"Quick check if the DZDMedLog webserver is running and can connect to the DB. This does not neccessarily mean that the whole system works. Check the `/health/report`-endpoint for a full check.",
)
async def get_health_status(
    health_read: HealthcheckRead = Depends(HealthcheckRead.get_crud),
) -> HealthCheck:
    return await health_read.get()


@fast_api_healthcheck_router.get(
    "/health/report",
    dependencies=[Security(login_only)],
    response_model=HealthCheckReport,
    description=f"Get a more detailed health report of the system.",
)
async def get_health_report(
    user: UserCRUD = Security(get_current_user),
    health_read: HealthcheckRead = Depends(HealthcheckRead.get_crud),
) -> HealthCheckReport:
    return await health_read.get_report()
