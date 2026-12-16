"""The per request access context: who asks, and with which effective rights.

Guards depend on `get_access_context`. It loads the inputs of the resolver once per request
(grants of the user, study states, token scope) and caches the result for the request, FastAPI
resolves a dependency only once per request.
"""

from dataclasses import dataclass, field
import datetime
from typing import Any, Dict, List, Optional
import uuid

from fastapi import Depends

from medlogserver.access.resolver import (
    EffectiveAccess,
    GrantInput,
    StudyState,
    TokenScope,
    resolve,
)
from medlogserver.api.auth.security import get_current_user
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
    # the managed API token of the request, if any (audit, token presets)
    token_auth_id: Optional[uuid.UUID] = None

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
    access = resolve(
        user_active=not user.deactivated,
        grants=await load_grants_of_user(grant_crud, user),
        studies=[
            StudyState(
                id=study.id, no_permissions=study.no_permissions, deactivated=study.deactivated
            )
            for study in study_rows
        ],
        now=now or get_now_datetime_witout_timezone(),
        token_scope=token_scope,
    )
    return AccessContext(
        user_id=user.id,
        user=user,
        access=access,
        study_names={study.id: study.display_name for study in study_rows},
        token_auth_id=token_auth_id,
    )


async def get_access_context(
    user: User = Depends(get_current_user),
    grant_crud: AccessGrantCRUD = Depends(AccessGrantCRUD.get_crud),
    study_crud: StudyCRUD = Depends(StudyCRUD.get_crud),
) -> AccessContext:
    """The access context of the request, resolved once per request.

    Token presets are not applied yet: every token acts with the full rights of its
    user, as before.
    """
    return await load_access_context(grant_crud, study_crud, user)
