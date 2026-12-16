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
    Request,
    Response,
)
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from typing import Annotated

from fastapi import Depends, APIRouter
from medlogserver.api.access_refusal_docs import access_denied_response
from medlogserver.api.paginator import (
    PaginatedResponse,
    create_query_params_class,
    QueryParamsInterface,
)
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
    assert_may_use_user_directory,
    assert_not_deactivating_the_last_admin,
    describe_live_grants,
    is_privileged_account,
)
from medlogserver.access.audit import account_audit_event, audit_event_by_user
from medlogserver.access.capabilities import Capability
from medlogserver.access.context import AccessContext
from medlogserver.access.guards import InHandlerCheck, RequireGlobal, in_handler, login_only
from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
from medlogserver.model._base_model import get_now_datetime_witout_timezone
from medlogserver.model.access_grant import AuditAction
from medlogserver.model.api_only.user_management import (
    AccountActivation,
    UserCreateRequest,
    UserProfileUpdate,
)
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
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Dieses Benutzerkonto gibt es nicht."
    )


@fast_api_user_manage_router.post(
    "/user",
    response_model=User,
    name="Create local user",
    description=(
        "Creates a new account in the local user database, with a password login if `password` "
        "is given. The new account is active and holds no rights: rights are given through "
        "`/api/access/grants`. With `expected_auth_source` `oidc` the account is created in "
        "advance for someone who will log in through an OpenID Connect provider: the first "
        "login with that user name uses this account and its rights, also when the provider "
        "does not create accounts automatically. An existing user name answers 409. "
        "Needs `user.manage` (user management, admin)."
    ),
)
async def create_user(
    request: Request,
    user_create: Annotated[UserCreateRequest, Body(description="The new account")],
    context: AccessContext = Security(RequireGlobal(Capability.USER_MANAGE)),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
) -> User:
    _refuse_password_in_the_query(request)
    event = audit_event_by_user(
        context,
        AuditAction.USER_CREATED,
        details={
            "user_name": user_create.user_name,
            "with_password": user_create.password is not None,
            "expected_auth_source": user_create.expected_auth_source,
        },
    )
    return await user_crud.create_with_password(
        user_create.to_user_create(),
        user_create.password,
        event,
        exception_if_exists=HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Den Benutzernamen „{user_create.user_name}“ gibt es bereits.",
        ),
    )


def _refuse_password_in_the_query(request: Request) -> None:
    """Older clients sent the password as query parameter `user_password`. Ignoring it would
    create an account without the expected login, and a URL ends up in access logs."""
    if "user_password" in request.query_params:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[
                {
                    "loc": ["query", "user_password"],
                    "msg": "Das Passwort gehört in den Body, Feld `password`.",
                    "type": "moved_to_body",
                }
            ],
        )


UserQueryParams: Type[QueryParamsInterface] = create_query_params_class(
    User, default_order_by_attr="user_name"
)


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
    users = await user_crud.list(show_deactivated=incl_deactivated, pagination=pagination)
    return PaginatedResponse(
        total_count=await user_crud.count(
            show_deactivated=incl_deactivated,
        ),
        offset=pagination.offset,
        count=len(users),
        items=users,
    )


# Only the fields the directory shows can be sorted by, so the order reveals nothing else.
UserDirectoryQueryParams: Type[QueryParamsInterface] = create_query_params_class(
    UserDirectoryEntry, default_order_by_attr="user_name"
)


# Registered before /user/{user_id}, which would otherwise take "directory" as a user id.
@fast_api_user_manage_router.get(
    "/user/directory",
    response_model=PaginatedResponse[UserDirectoryEntry],
    description=(
        "Find accounts to give them access: user name, display name and whether the account "
        "is deactivated, no e-mail and no rights. `q` searches user name and display name. "
        "Sorted by user name unless `order_by` says otherwise. "
        "Needs `user.read`, or `access.manage` on at least one study."
    ),
)
async def list_user_directory(
    q: Optional[str] = Query(default=None, max_length=128, description="Search text."),
    pagination: QueryParamsInterface = Depends(UserDirectoryQueryParams),
    check: InHandlerCheck = Security(in_handler([Capability.USER_READ, Capability.ACCESS_MANAGE])),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
) -> PaginatedResponse[UserDirectoryEntry]:
    assert_may_use_user_directory(check)
    users = await user_crud.list_directory(q, pagination)
    return PaginatedResponse(
        total_count=await user_crud.count_directory(q),
        offset=pagination.offset,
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
        "Change the profile of an account. Rights are changed through `/api/access/grants`, "
        f"(de)activation through `PUT /api/user/{{user_id}}/deactivated`. {NEEDS_USER_MANAGE_API_INFO}"
    ),
)
async def update_user(
    user_id: uuid.UUID,
    patched_user: Annotated[UserProfileUpdate, Body(description="The changed profile fields")],
    check: InHandlerCheck = Security(
        in_handler([Capability.USER_MANAGE, Capability.ACCESS_GRANT_GLOBAL])
    ),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
) -> User:
    check.require_global(Capability.USER_MANAGE)
    target = await user_crud.get(
        user_id, show_deactivated=True, raise_exception_if_none=_user_not_found()
    )
    assert_can_change_account(check, await is_privileged_account(grant_crud, target))
    # Compared before the update, which changes `target` in place.
    changes = _changed_profile_fields(target, patched_user)
    if changes:
        audit_crud.add_to_transaction(
            account_audit_event(
                check.context, AuditAction.USER_UPDATED, target, details={"changes": changes}
            )
        )
    return await user_crud.update(user_update=patched_user.to_user_update(), user_id=user_id)


def _changed_profile_fields(target: User, patched_user: UserProfileUpdate) -> dict:
    """Old and new value of every field the update really changes. The email is a login
    name, so the audit log must show what it was before."""
    return {
        field: {"old": getattr(target, field), "new": new_value}
        for field, new_value in patched_user.model_dump(exclude_unset=True).items()
        if getattr(target, field) != new_value
    }


@fast_api_user_manage_router.put(
    "/user/{user_id}/deactivated",
    response_model=User,
    description=(
        "Deactivate or reactivate an account. A deactivated account can not log in, its "
        "rights pause and apply again on reactivation. Nobody deactivates their own account, "
        "and the last administrator can not be deactivated (409). Possible in every access "
        f"management mode. {NEEDS_USER_MANAGE_API_INFO}"
    ),
    responses={
        status.HTTP_409_CONFLICT: access_denied_response(
            "The account is the last active administrator (reason `last_admin`)."
        ),
    },
)
async def set_user_deactivated(
    user_id: uuid.UUID,
    activation: AccountActivation,
    check: InHandlerCheck = Security(
        in_handler([Capability.USER_MANAGE, Capability.ACCESS_GRANT_GLOBAL])
    ),
    user_crud: UserCRUD = Depends(UserCRUD.get_crud),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
) -> User:
    check.require_global(Capability.USER_MANAGE)
    target = await user_crud.get(
        user_id, show_deactivated=True, raise_exception_if_none=_user_not_found()
    )
    assert_can_change_account(check, await is_privileged_account(grant_crud, target))
    if activation.deactivated == target.deactivated:
        return target
    now = get_now_datetime_witout_timezone()
    if activation.deactivated:
        assert_not_deactivating_own_account(check.context.user_id, target.id)
        await assert_not_deactivating_the_last_admin(grant_crud, target, now)
        event = account_audit_event(check.context, AuditAction.USER_DEACTIVATED, target)
    else:
        event = account_audit_event(
            check.context,
            AuditAction.USER_REACTIVATED,
            target,
            details={"grants_live_again": await describe_live_grants(grant_crud, target, now)},
        )
    audit_crud.add_to_transaction(event)
    return await user_crud.update(
        user_update=UserUpdateByAdmin(deactivated=activation.deactivated), user_id=user_id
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
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
) -> User:
    check.require_global(Capability.USER_MANAGE)
    if new_password != new_password_repeated:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="new password and repeated new password do not match",
        )
    # Like the other routes on one account: an admin may give a deactivated account a new
    # password before reactivating it.
    user = await user_crud.get(
        user_id=user_id, show_deactivated=True, raise_exception_if_none=_user_not_found()
    )
    assert_can_set_password(check, user, await is_privileged_account(grant_crud, user))
    user_auth_pw = await user_auth_crud.get_basic_auth_source_by_user_id(user_id)
    audit_crud.add_to_transaction(
        account_audit_event(check.context, AuditAction.PASSWORD_SET, user)
    )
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
    audit_crud: AccessAuditEventCRUD = Depends(AccessAuditEventCRUD.get_crud),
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
    audit_crud.add_to_transaction(
        account_audit_event(
            check.context,
            AuditAction.TOKEN_REVOKED,
            target,
            details={"token_id": str(token.id)},
        )
    )
    await user_auth_crud.delete(token.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
