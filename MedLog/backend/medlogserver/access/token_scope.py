"""The scope of managed API tokens: a preset, optionally limited to selected studies.

The resolver applies the scope (see `resolver.py`, step 6). This module stores and reads it,
checks a scope for a new token, and explains refusals: when the user holds a right but the token
does not, the refusal says so, instead of naming roles the user already has.

Presets only limit capabilities. Routes without a capability (`login_only`) are not limited by
that, so a token whose preset only reads or exports may use them only with reading methods:
it must not change the profile or password of its owner. The same holds for actions inside
`in_handler` routes that need no capability, such as giving up an own role
(`assert_token_may_give_up_own_grant`).
"""

from typing import TYPE_CHECKING, Iterable, Optional
import uuid

from fastapi import HTTPException, status

from medlogserver.access import errors
from medlogserver.access.capabilities import Capability
from medlogserver.access.resolver import (
    TOKEN_PRESET_STUDY_CAPABILITIES,
    EffectiveAccess,
    TokenPreset,
    TokenScope,
)
from medlogserver.access.roles import GrantScope
from medlogserver.log import get_logger
from medlogserver.model.user_auth import UserAuth

if TYPE_CHECKING:
    from medlogserver.access.context import AccessContext

log = get_logger()

READING_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def read_stored_token_scope(token: UserAuth) -> Optional[TokenScope]:
    """The scope of a managed API token. `None` (tokens created before presets existed)
    means the full rights of the owner.

    An unreadable scope refuses the token instead of ignoring the scope: ignoring it would
    give a token that was meant to be restricted the full rights of its owner.
    """
    try:
        return TokenScope.from_stored(token.scope)
    except ValueError as error:
        log.error(f"Refusing API token '{token.id}': its stored scope can not be read ({error})")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                "Die Einschränkungen dieses API-Tokens lassen sich nicht lesen. Bitte legen Sie "
                "in der Token-Verwaltung von MedLog ein neues Token an."
            ),
        )


def build_scope_for_new_token(
    owner_access: EffectiveAccess,
    preset: TokenPreset,
    study_ids: Optional[Iterable[uuid.UUID]],
) -> TokenScope:
    """The scope of a token the owner creates. `study_ids=None` means all studies, including
    ones created later.

    The owner may only name studies they can see; another study answers like a missing one,
    so a token request does not reveal which studies exist.
    """
    if study_ids is None:
        return TokenScope(preset=preset, studies=None)
    studies = frozenset(study_ids)
    for study_id in sorted(studies):
        if not owner_access.can_view_study(study_id):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Die Studie mit der ID {study_id} gibt es nicht oder Sie haben keinen Zugriff darauf.",
            )
    return TokenScope(preset=preset, studies=studies)


def raise_if_token_scope_hides_study(context: "AccessContext", study_id: uuid.UUID) -> None:
    """Called when the request can not see the study. If the owner can, the token is the
    reason: say so instead of answering 404 for a study the owner works in."""
    owner_access = context.access_without_token_scope
    if owner_access is None or not owner_access.can_view_study(study_id):
        return
    raise errors.study_outside_token_scope(context.token_scope.preset, context.study_name(study_id))


def raise_if_token_scope_withholds_study_capability(
    context: "AccessContext", capability: Capability, study_id: uuid.UUID
) -> None:
    owner_access = context.access_without_token_scope
    if owner_access is None or not (
        owner_access.has_study(capability, study_id)
        or owner_access.is_suppressed_by_deactivation(capability, study_id)
    ):
        return
    token_scope = context.token_scope
    if token_scope.studies is not None and study_id not in token_scope.studies:
        raise errors.study_outside_token_scope(token_scope.preset, context.study_name(study_id))
    raise errors.capability_withheld_by_token_preset(
        token_scope.preset, capability, context.study_name(study_id)
    )


def raise_if_token_scope_withholds_global_capability(
    context: "AccessContext", capability: Capability
) -> None:
    owner_access = context.access_without_token_scope
    if owner_access is None or not owner_access.has_global(capability):
        return
    token_scope = context.token_scope
    if token_scope.preset == TokenPreset.FULL:
        raise errors.instance_capability_withheld_by_token_studies(capability)
    raise errors.capability_withheld_by_token_preset(token_scope.preset, capability)


def raise_if_token_scope_withholds_any_study_capability(
    context: "AccessContext", capability: Capability
) -> None:
    owner_access = context.access_without_token_scope
    if owner_access is None or not owner_access.has_any_study(capability):
        return
    token_scope = context.token_scope
    preset_capabilities = TOKEN_PRESET_STUDY_CAPABILITIES[token_scope.preset]
    if preset_capabilities is not None and capability not in preset_capabilities:
        raise errors.capability_withheld_by_token_preset(token_scope.preset, capability)
    raise errors.capability_outside_token_studies(token_scope.preset, capability)


def token_scope_refusal_of_giving_up_own_grant(
    context: "AccessContext", grant_scope: str, grant_study_id: Optional[uuid.UUID]
) -> Optional[errors.AccessDenied]:
    """Why the token of the request may not give up a role of its owner, or `None`.

    Giving up an own role needs no capability, so the limits the resolver puts on the token
    do not reach it and are applied here instead. A token that only reads or exports does not
    change the account of its owner. A token limited to studies acts only inside them: it may
    give up a role on one of its studies, not one on another study, on all studies or on the
    instance.
    """
    token_scope = context.token_scope
    if token_scope is None:
        return None
    if token_scope.preset != TokenPreset.FULL:
        return errors.account_change_refused_for_token_preset(token_scope.preset)
    if token_scope.studies is None:
        return None
    if grant_scope != GrantScope.STUDY:
        return errors.own_grant_beyond_token_studies()
    study_id = uuid.UUID(str(grant_study_id))
    if study_id in token_scope.studies:
        return None
    return errors.study_outside_token_scope(token_scope.preset, context.study_name(study_id))


def assert_token_may_give_up_own_grant(
    context: "AccessContext", grant_scope: str, grant_study_id: Optional[uuid.UUID]
) -> None:
    refusal = token_scope_refusal_of_giving_up_own_grant(context, grant_scope, grant_study_id)
    if refusal is not None:
        raise refusal


def assert_token_may_use_route_without_capability(
    context: "AccessContext", http_method: str
) -> None:
    """For `login_only` routes: a token whose preset only reads or exports may only read."""
    token_scope = context.token_scope
    if token_scope is None or token_scope.preset == TokenPreset.FULL:
        return
    if http_method.upper() in READING_METHODS:
        return
    raise errors.account_change_refused_for_token_preset(token_scope.preset)
