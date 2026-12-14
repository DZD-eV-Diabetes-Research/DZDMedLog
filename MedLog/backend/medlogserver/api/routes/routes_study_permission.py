from typing import Annotated, Sequence, List, NoReturn, Type
from datetime import datetime, timedelta, timezone
import uuid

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

from typing import Annotated

from fastapi import Depends, APIRouter

from medlogserver.access import errors
from medlogserver.access.capabilities import Capability
from medlogserver.access.guards import RequireStudy, StudyGuard, login_only
from medlogserver.access.loaders import load_study
from medlogserver.db.study import StudyCRUD
from medlogserver.db.user import UserCRUD
from medlogserver.model.study_permission import (
    StudyPermisson,
    StudyPermissionRead,
    StudyPermissonUpdate,
)
from medlogserver.model.study_permission_doc import StudyPermissionDesc
from medlogserver.db.study_permission import StudyPermissonCRUD
from medlogserver.config import Config
from medlogserver.api.paginator import (
    PaginatedResponse,
    create_query_params_class,
    QueryParamsInterface,
)

config = Config()

from medlogserver.log import get_logger

log = get_logger()


# The routes of this module are replaced by the access API (grants per role). Until then
# they keep working on the old permission table, which the access context still reads.
fast_api_permissions_router: APIRouter = APIRouter()

StudyPermissonQueryParams: Type[QueryParamsInterface] = create_query_params_class(
    StudyPermissionRead
)


#############
@fast_api_permissions_router.get(
    "/study/permissions/available",
    response_model=List[StudyPermissionDesc],
    description=f"List all permissons names you can apply to a user per study.",
    dependencies=[Security(login_only)],
)
async def list_available_study_permissions_with_description() -> List[StudyPermissionDesc]:
    docs = []
    for name, field_info in StudyPermissonUpdate.model_fields.items():
        docs.append(
            StudyPermissionDesc(
                study_permission_name=name, description=field_info.description
            )
        )
    return docs


#############
@fast_api_permissions_router.get(
    "/study/{study_id}/permissions",
    response_model=PaginatedResponse[StudyPermissionRead],
    description=f"List all access permissons for a study. Needs `access.manage` on the study.",
)
async def list_study_permissions(
    guard: StudyGuard = Security(RequireStudy(Capability.ACCESS_MANAGE)),
    permission_crud: StudyPermissonCRUD = Depends(StudyPermissonCRUD.get_crud),
    pagination: QueryParamsInterface = Depends(StudyPermissonQueryParams),
) -> PaginatedResponse[StudyPermissionRead]:
    result_items = await permission_crud.list(filter_study_id=guard.study_id, pagination=pagination)
    return PaginatedResponse(
        total_count=await permission_crud.count(filter_study_id=guard.study_id),
        offset=pagination.offset,
        count=len(result_items),
        items=result_items,
    )


############
@fast_api_permissions_router.get(
    "/study/{study_id}/permissions/me",
    response_model=StudyPermissionRead,
    description=(
        "The caller's permission flags for a study, derived from the effective access: "
        "`is_study_viewer` = reads data, `is_study_interviewer` = enters data (also while "
        "the study is deactivated), `is_study_admin` = configures the study."
    ),
)
async def get_my_permission_for_study(
    guard: StudyGuard = Security(RequireStudy(Capability.STUDY_VIEW)),
    permission_crud: StudyPermissonCRUD = Depends(StudyPermissonCRUD.get_crud),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
) -> StudyPermisson:
    # Built from the effective access instead of the stored row, so the client gates
    # exactly what the server enforces (open studies, instance and all-studies grants
    # included). The stored row is not changed.
    study_access = guard.study_access
    granted = study_access.capabilities | study_access.suppressed_by_deactivation
    stored = await permission_crud.get_by_user_and_study(guard.user.id, guard.study_id)
    permission = StudyPermisson(
        id=stored.id if stored else uuid.uuid4(),
        user_id=guard.user.id,
        study_id=guard.study_id,
        is_study_viewer=Capability.DATA_READ in granted,
        is_study_interviewer=Capability.DATA_WRITE in granted,
        is_study_admin=Capability.STUDY_CONFIGURE in granted,
    )
    permission.user_ref = guard.user
    permission.study_ref = await load_study(study_crud, guard.study_id)
    return permission


############
@fast_api_permissions_router.get(
    "/study/{study_id}/permissions/{user_id}",
    response_model=StudyPermissionRead,
    description=f"Get the permission details for this user for a certain study.",
)
async def get_permission_details(
    user_id: uuid.UUID,
    guard: StudyGuard = Security(RequireStudy(Capability.ACCESS_MANAGE)),
    permission_crud: StudyPermissonCRUD = Depends(StudyPermissonCRUD.get_crud),
) -> StudyPermisson:
    return await permission_crud.get_by_user_and_study(
        user_id,
        guard.study_id,
        raise_exception_if_none=HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This user has not permission defined for this study",
        ),
    )


@fast_api_permissions_router.put(
    "/study/{study_id}/permissions/{user_id}",
    response_model=StudyPermissionRead,
    description=(
        "Create or update new study permision for a user. Needs `access.manage` on the "
        "study. Nobody changes their own permissions; the target user must exist and be active."
    ),
)
async def create_or_update_permission(
    user_id: uuid.UUID,
    study_perm: StudyPermissonUpdate,
    guard: StudyGuard = Security(RequireStudy(Capability.ACCESS_MANAGE)),
    permission_crud: StudyPermissonCRUD = Depends(StudyPermissonCRUD.get_crud),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
) -> StudyPermisson:
    if user_id == guard.user.id:
        raise errors.self_action(
            "Niemand kann die eigenen Rechte ändern. Eine andere Person mit dem Recht "
            f"„Zugriff vergeben“ kann das tun: {', '.join(errors.role_labels_providing(Capability.ACCESS_MANAGE))}."
        )
    await user_crud.get(
        user_id,
        raise_exception_if_none=HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Diesen Benutzer gibt es nicht, oder das Konto ist deaktiviert.",
        ),
    )
    return await permission_crud.update_or_create_if_not_exists(
        user_id=user_id, study_id=guard.study_id, study_permission=study_perm
    )


@fast_api_permissions_router.delete(
    "/study/{study_id}/permissions/{user_id}",
    description=f"Delete study permission for user. This removes all permission the user has for this study (But the user still can have access through global admin role.)",
    response_class=Response,
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": None},
        status.HTTP_403_FORBIDDEN: {"model": None},
    },
)
async def delete_study_permission(
    user_id: uuid.UUID,
    guard: StudyGuard = Security(RequireStudy(Capability.ACCESS_MANAGE)),
    permission_crud: StudyPermissonCRUD = Depends(StudyPermissonCRUD.get_crud),
):
    permission = await permission_crud.get_by_user_and_study(
        user_id,
        guard.study_id,
        raise_exception_if_none=HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This user has no permission defined for this study",
        ),
    )
    log.info(f"Delete permission for user {user_id} on study {guard.study_id}")
    await permission_crud.delete(id_=permission.id)
