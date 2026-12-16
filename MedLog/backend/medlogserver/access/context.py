"""The per request access context: who asks, and with which effective rights.

Guards depend on `get_access_context`. It loads the inputs of the resolver once per request
(grants of the user, study states, token scope) and caches the result for the request, FastAPI
resolves a dependency only once per request.

A request with a managed API token gets the rights of the token owner, limited by the token
scope (`token_scope.py`). Without a scope, or with a token from a token login endpoint, the
request has the full rights of the user.
"""

from dataclasses import dataclass, field
import datetime
from typing import Any, Dict, List, Optional
import uuid

from fastapi import Depends, Request

from medlogserver.access.resolver import (
    EffectiveAccess,
    GrantInput,
    StudyState,
    TokenScope,
    resolve,
)
from medlogserver.access.token_scope import read_stored_token_scope
from medlogserver.api.auth.security import (
    get_api_token_id_of_request,
    get_current_user,
    get_managed_api_token_of_request,
)
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.model._base_model import get_now_datetime_witout_timezone
from medlogserver.model.user import User

@dataclass
class AccessContext:
    user_id: uuid.UUID
    # the authenticated `User` row
    user: Any
    access: EffectiveAccess
    # display names, for messages
    study_names: Dict[uuid.UUID, Optional[str]] = field(default_factory=dict)
    # The API token of the request, managed token or login token, for the audit log. `None`
    # in a browser session.
    token_auth_id: Optional[uuid.UUID] = None
    # The scope of a managed token and the rights of the user without it, both only set when
    # the scope restricts. Refusals compare the two to say that the token, not the user, lacks
    # a right.
    token_scope: Optional[TokenScope] = None
    access_without_token_scope: Optional[EffectiveAccess] = None

    def study_name(self, study_id: uuid.UUID) -> Optional[str]:
        return self.study_names.get(study_id)


async def load_grants_of_user(grant_crud: AccessGrantCRUD, user: User) -> List[GrantInput]:
    """The stored grants of `user`, as input of the resolver."""
    return [
        GrantInput(
            role=grant.role,
            scope=grant.scope,
            source=grant.source,
            study_id=grant.study_id,
            expires_at=grant.expires_at,
            grant_id=grant.id,
        )
        for grant in await grant_crud.list_by_user(user.id)
    ]


async def load_access_context(
    grant_crud: AccessGrantCRUD,
    study_crud: StudyCRUD,
    user: User,
    *,
    now: Optional[datetime.datetime] = None,
    token_scope: Optional[TokenScope] = None,
    token_auth_id: Optional[uuid.UUID] = None,
) -> AccessContext:
    """Load the grants of `user` and the state of every study, and resolve them.

    Two queries per request: the grants of one user, and id, flags and name of every study
    (a MedLog instance holds few studies). Deactivated studies are included, the resolver
    decides what they still allow.
    """
    study_rows = await study_crud.list_access_states()
    resolver_inputs = dict(
        user_active=not user.deactivated,
        grants=await load_grants_of_user(grant_crud, user),
        studies=[
            StudyState(
                id=study.id, no_permissions=study.no_permissions, deactivated=study.deactivated
            )
            for study in study_rows
        ],
        now=now or get_now_datetime_witout_timezone(),
    )
    access = resolve(**resolver_inputs)
    access_without_token_scope = None
    if token_scope is not None and not token_scope.is_unrestricted():
        access_without_token_scope = access
        access = resolve(**resolver_inputs, token_scope=token_scope)
    else:
        token_scope = None
    return AccessContext(
        user_id=user.id,
        user=user,
        access=access,
        study_names={study.id: study.display_name for study in study_rows},
        token_auth_id=token_auth_id,
        token_scope=token_scope,
        access_without_token_scope=access_without_token_scope,
    )


async def get_access_context(
    request: Request,
    user: User = Depends(get_current_user),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
) -> AccessContext:
    """The access context of the request, resolved once per request."""
    managed_token = get_managed_api_token_of_request(request)
    return await load_access_context(
        grant_crud,
        study_crud,
        user,
        # Only managed tokens carry a scope, a login token has the full rights of its user.
        token_scope=(
            read_stored_token_scope(managed_token) if managed_token is not None else None
        ),
        token_auth_id=get_api_token_id_of_request(request),
    )
