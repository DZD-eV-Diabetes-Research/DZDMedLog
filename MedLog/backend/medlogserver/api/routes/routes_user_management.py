from typing import Annotated, Sequence, List, Optional, Type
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
    Response,
)
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from typing import Annotated

from fastapi import Depends, APIRouter
from medlogserver.api.paginator import (
    PaginatedResponse,
    create_query_params_class,
    QueryParamsInterface,
)
from medlogserver.model.user_role import UserRoleApiRead
from medlogserver.db.user import (
    User,
    UserCRUD,
    UserCreate,
    UserUpdate,
    UserUpdateByUser,
    UserUpdateByAdmin,
)
from medlogserver.db.user_auth import (
    UserAuth,
    UserAuthCreate,
    UserAuthUpdate,
    UserAuthCRUD,
    AllowedAuthSchemeType,
)
from medlogserver.access.accounts import (
    assert_can_change_account,
    assert_can_set_password,
    assert_not_deactivating_own_account,
    is_privileged_account,
)
from medlogserver.access.capabilities import Capability
from medlogserver.access.guards import InHandlerCheck, RequireGlobal, in_handler, login_only
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.model.api_only.access import UserDirectoryEntry
from medlogserver.model.api_only.api_token import ApiTokenRead


from medlogserver.config import Config

config = Config()

from medlogserver.log import get_logger

log = get_logger()


fast_api_user_manage_router: APIRouter = APIRouter()

NEEDS_USER_READ_API_INFO = "Needs `user.read` (user management, admin)."
NEEDS_USER_MANAGE_API_INFO = (
    "Needs `user.manage` (user management, admin). Accounts with rights beyond single studies "
    "(admins, user managers, study coordinators, exporters of all studies) are changed only by "
    "admins (`access.grant_global`)."
)


def _user_not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")


@fast_api_user_manage_router.post(
    "/user",
    response_model=User,
    name="Create local user",
    description=(
        "Creates a new user in the local user database. `id`, `roles` and `deactivated` in the "
        "body are ignored: the new account is active and holds no rights. "
        "Needs `user.manage` (user management, admin)."
    ),
    dependencies=[Security(RequireGlobal(Capability.USER_MANAGE))],
)
async def create_user(
    user_create: Annotated[
        UserCreate, Body(description="A json body with the user details")
    ],
    user_password: Annotated[
        str,
        Query(
            description="The password for the created user. If non is defined the user will be created but not able to login until an admin user defines a password.",
        ),
    ] = None,
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    user_auth_crud: UserAuthCRUD = Depends(UserAuthCRUD.get_crud),
) -> User:
    # A new account starts without rights: rights are given through the role routes, where
    # they are checked. The id is always chosen by the server.
    user_create = UserCreate.model_validate(
        user_create.model_dump(exclude={"id", "roles", "deactivated"})
    )
    user_create: User = await user_crud.create(
        user_create,
        raise_custom_exception_if_exists=HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User allready exists",
            headers={"WWW-Authenticate": "Bearer"},
        ),
    )
    if user_password:
        user_auth: UserAuth = await user_auth_crud.create(
            UserAuthCreate(
                user_id=user_create.id,
                auth_source_type=AllowedAuthSchemeType.basic,
                basic_password=user_password,
            )
        )
    return user_create


UserQueryParams: Type[QueryParamsInterface] = create_query_params_class(User)


@fast_api_user_manage_router.get(
    "/user",
    response_model=PaginatedResponse[User],
    description=f"List all user accounts. {NEEDS_USER_READ_API_INFO}",
    dependencies=[Security(RequireGlobal(Capability.USER_READ))],
)
async def list_users(
    incl_deactivated: bool = Query(
        default=False, description="Also list deactivated users."
    ),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    pagination: QueryParamsInterface = Depends(UserQueryParams),
) -> PaginatedResponse[User]:
    users = await user_crud.list(show_deactivated=incl_deactivated)
    return PaginatedResponse(
        total_count=await user_crud.count(
            show_deactivated=incl_deactivated,
        ),
        offset=pagination.offset,
        count=len(users),
        items=users,
    )


# Registered before /user/{user_id}, which would otherwise take "directory" as a user id.
@fast_api_user_manage_router.get(
    "/user/directory",
    response_model=PaginatedResponse[UserDirectoryEntry],
    description=(
        "Find accounts to give them access: user name, display name and whether the account "
        "is deactivated, no e-mail and no rights. `q` searches user name and display name. "
        "Needs `user.read`, or `access.manage` on at least one study."
    ),
)
async def list_user_directory(
    q: Optional[str] = Query(default=None, max_length=128, description="Search text."),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    check: InHandlerCheck = Security(in_handler([Capability.USER_READ, Capability.ACCESS_MANAGE])),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
) -> PaginatedResponse[UserDirectoryEntry]:
    if not check.has_global(Capability.USER_READ):
        check.require_any_study(Capability.ACCESS_MANAGE)
    users = await user_crud.list_directory(q, offset=offset, limit=limit)
    return PaginatedResponse(
        total_count=await user_crud.count_directory(q),
        offset=offset,
        count=len(users),
        items=[UserDirectoryEntry.from_user(user) for user in users],
    )


@fast_api_user_manage_router.get(
    "/user/{user_id}",
    response_model=User,
    description=f"Get account data from a user by its id. {NEEDS_USER_READ_API_INFO}",
    dependencies=[Security(RequireGlobal(Capability.USER_READ))],
)
async def get_user(
    user_id: uuid.UUID,
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
) -> User:
    return await user_crud.get(
        user_id, show_deactivated=True, raise_exception_if_none=_user_not_found()
    )


@fast_api_user_manage_router.patch(
    "/user/{user_id}",
    response_model=User,
    description=(
        "Change the account data of a user. `id` in the body is ignored. Changing `roles` needs "
        "`access.grant_global` (admin). Nobody deactivates their own account. "
        f"{NEEDS_USER_MANAGE_API_INFO}"
    ),
)
async def update_user(
    user_id: uuid.UUID,
    patched_user: Annotated[
        UserUpdateByAdmin, Body(description="The user object with changed data")
    ],
    check: InHandlerCheck = Security(
        in_handler([Capability.USER_MANAGE, Capability.ACCESS_GRANT_GLOBAL])
    ),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
) -> User:
    check.require_global(Capability.USER_MANAGE)
    target = await user_crud.get(
        user_id, show_deactivated=True, raise_exception_if_none=_user_not_found()
    )
    assert_can_change_account(check, await is_privileged_account(grant_crud, target))
    changes = patched_user.model_dump(exclude_unset=True, exclude={"id"})
    if changes.get("deactivated") is True:
        assert_not_deactivating_own_account(check.context.user_id, target.id)
    if "roles" in changes and set(changes["roles"]) != set(target.roles or []):
        # Until rights are granted through grants only, `roles` hands out instance rights.
        check.require_global(Capability.ACCESS_GRANT_GLOBAL)
    return await user_crud.update(
        user_update=UserUpdateByAdmin.model_validate(changes), user_id=user_id
    )


@fast_api_user_manage_router.put(
    "/user/{user_id}/password",
    response_model=User,
    description=(
        "Set the password of a user. On an account that logs in through an OpenID Connect "
        "provider this adds a basic login, which only admins may do. "
        f"{NEEDS_USER_MANAGE_API_INFO}"
    ),
)
async def set_user_password(
    user_id: uuid.UUID,
    new_password: str = Form(),
    new_password_repeated: str = Form(
        description="For good measure we require the password twice to mitiage typos.",
    ),
    check: InHandlerCheck = Security(
        in_handler([Capability.USER_MANAGE, Capability.ACCESS_GRANT_GLOBAL])
    ),
    user_auth_crud: UserAuthCRUD = Depends(UserAuthCRUD.get_crud),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
) -> User:
    check.require_global(Capability.USER_MANAGE)
    if new_password != new_password_repeated:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="new password and repeated new password do not match",
        )
    user = await user_crud.get(user_id=user_id, raise_exception_if_none=_user_not_found())
    assert_can_set_password(check, user, await is_privileged_account(grant_crud, user))
    user_auth_pw = await user_auth_crud.get_basic_auth_source_by_user_id(user_id)

    if user_auth_pw is None:
        log.debug(f"First time set password for user '{user.user_name}'")
        # lets create a userAuth with the new password
        user_auth_create = UserAuthCreate(
            user_id=user_id,
            auth_source_type=AllowedAuthSchemeType.basic,
            basic_password=new_password,
        )
        user_auth_pw: UserAuth = await user_auth_crud.create(user_auth_create)
    else:
        user_auth_update = UserAuthUpdate(basic_password=new_password)
        user_auth_pw = await user_auth_crud.update(
            user_auth_update=user_auth_update, id_=user_auth_pw.id
        )
    return user


@fast_api_user_manage_router.get(
    "/role",
    response_model=List[UserRoleApiRead],
    name="Get Roles",
    description=f"List available roles",
    dependencies=[Security(login_only)],
)
async def list_roles() -> List[UserRoleApiRead]:
    return [
        UserRoleApiRead(
            role_name=config.ADMIN_ROLE_NAME,
            description="The admin role enables the user to access and edit all studies.",
            has_admin_permissions=True,
            has_usermanager_permissions=True,
        ),
        UserRoleApiRead(
            role_name=config.USERMANAGER_ROLE_NAME,
            description="The user manager role allows a user to edit all user allocation for all studies.",
            has_admin_permissions=False,
            has_usermanager_permissions=True,
        ),
    ]


# Available regardless of API_TOKEN_MANAGEMENT_ENABLED, so a user manager can still clean
# up after the feature was switched off.
@fast_api_user_manage_router.get(
    "/user/{user_id}/api-token",
    response_model=List[ApiTokenRead],
    description=f"List the API tokens of a user, newest first. The secret part of a token can not be recalled. {NEEDS_USER_READ_API_INFO}",
    dependencies=[Security(RequireGlobal(Capability.USER_READ))],
)
async def list_api_tokens_of_user(
    user_id: uuid.UUID,
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    user_auth_crud: UserAuthCRUD = Depends(UserAuthCRUD.get_crud),
) -> List[ApiTokenRead]:
    await user_crud.get(
        user_id, show_deactivated=True, raise_exception_if_none=_user_not_found()
    )
    tokens = await user_auth_crud.list_api_tokens_by_user_id(user_id)
    return [ApiTokenRead.from_user_auth(token) for token in tokens]


@fast_api_user_manage_router.delete(
    "/user/{user_id}/api-token/{api_token_id}",
    response_class=Response,
    status_code=status.HTTP_204_NO_CONTENT,
    description=f"Revoke an API token of a user, e.g. when it leaked. It stops working immediately. {NEEDS_USER_MANAGE_API_INFO}",
)
async def revoke_api_token_of_user(
    user_id: uuid.UUID,
    api_token_id: uuid.UUID,
    check: InHandlerCheck = Security(
        in_handler([Capability.USER_MANAGE, Capability.ACCESS_GRANT_GLOBAL])
    ),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    user_auth_crud: UserAuthCRUD = Depends(UserAuthCRUD.get_crud),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
):
    check.require_global(Capability.USER_MANAGE)
    target = await user_crud.get(
        user_id, show_deactivated=True, raise_exception_if_none=_user_not_found()
    )
    assert_can_change_account(check, await is_privileged_account(grant_crud, target))
    token = await user_auth_crud.get_api_token_of_user(user_id, api_token_id)
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API token not found.",
        )
    await user_auth_crud.delete(token.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
