"""The per request access context: who asks, and with which effective rights.

Guards depend on `get_access_context`. It loads the inputs of the resolver once per request
(grants of the user, study states, token scope) and caches the result for the request, FastAPI
resolves a dependency only once per request.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, Optional
import uuid

from medlogserver.access.resolver import EffectiveAccess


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


async def get_access_context() -> AccessContext:
    """Placeholder, replaced by the database backed implementation.

    Tests override this dependency (`app.dependency_overrides`).
    """
    raise NotImplementedError("The access context is not wired to the database yet")
