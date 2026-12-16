"""Turn the grants of a user into effective capabilities.

`resolve()` is a pure function: no database, no config, no clock. The caller (the per request
`AccessContext`) loads the inputs once and passes them in. Guards, `/user/me/access` and the
access pages all use the same result, so what the client is told and what the server enforces
can not drift apart.

Evaluation:

1. A deactivated user has no rights at all.
2. Expired grants (`expires_at <= now`) are ignored. The cleanup job removes them later.
3. Grants with an unknown role, a role that does not fit the scope or a study the resolver was
   not told about are ignored.
4. Every active user gets the virtual grants `interviewer` and `exporter` with source
   `open_access` on every open study (`Study.no_permissions`).
5. Rights are the union of all grants.
6. A token scope intersects the result: the preset limits the capabilities, a study list limits
   every source to those studies. A preset other than `full` and a study list both remove the
   instance capabilities. Without token scope the request has the full rights of the user.
7. On a deactivated study, capabilities marked `blocked_when_study_deactivated` are moved from
   `capabilities` to `suppressed_by_deactivation`.
"""

from dataclasses import dataclass, field
import datetime
from typing import Dict, FrozenSet, Iterable, List, Optional, Set, Tuple
import uuid

from medlogserver.access.capabilities import (
    BLOCKED_WHEN_STUDY_DEACTIVATED,
    Capability,
    is_study_capability,
)
from medlogserver.access.roles import ROLES, GrantScope, GrantSource, RoleKey
from medlogserver.model.api_token_scope import TokenPreset, TokenScope
from medlogserver.log import get_logger

log = get_logger()

# The virtual grants every logged in user gets on an open study: work as interviewer,
# including export, as before the capability model.
OPEN_ACCESS_ROLES = (RoleKey.INTERVIEWER, RoleKey.EXPORTER)


TOKEN_PRESET_LABELS: Dict[TokenPreset, str] = {
    TokenPreset.FULL: "Vollzugriff",
    TokenPreset.READ: "Nur lesen",
    TokenPreset.EXPORT: "Nur Datenexport",
}


TOKEN_PRESET_STUDY_CAPABILITIES: Dict[TokenPreset, Optional[FrozenSet[Capability]]] = {
    TokenPreset.FULL: None,  # no limit
    TokenPreset.READ: frozenset({Capability.STUDY_VIEW, Capability.DATA_READ}),
    TokenPreset.EXPORT: frozenset(
        {Capability.STUDY_VIEW, Capability.DATA_READ, Capability.EXPORT_RUN}
    ),
}


@dataclass(frozen=True)
class GrantInput:
    role: str
    scope: GrantScope
    source: str
    study_id: Optional[uuid.UUID] = None
    expires_at: Optional[datetime.datetime] = None
    grant_id: Optional[uuid.UUID] = None


@dataclass(frozen=True)
class StudyState:
    id: uuid.UUID
    no_permissions: bool = False
    deactivated: bool = False


@dataclass(frozen=True)
class RoleAssignment:
    """One role a user holds, and where it comes from. `study_id` is set for scope study."""

    role: str
    scope: GrantScope
    source: str
    grant_id: Optional[uuid.UUID] = None
    expires_at: Optional[datetime.datetime] = None
    study_id: Optional[uuid.UUID] = None


@dataclass(frozen=True)
class StudyAccess:
    study_id: uuid.UUID
    deactivated: bool
    no_permissions: bool
    capabilities: FrozenSet[Capability]
    # granted, but not effective because the study is deactivated
    suppressed_by_deactivation: FrozenSet[Capability]
    # every assignment that contributes to this study (study, all_studies, instance, open_access)
    roles: tuple

    def has(self, capability: Capability) -> bool:
        return capability in self.capabilities

    def can_view(self) -> bool:
        return Capability.STUDY_VIEW in self.capabilities


@dataclass(frozen=True)
class EffectiveAccess:
    user_active: bool
    instance_roles: tuple
    instance_capabilities: FrozenSet[Capability]
    # study capabilities that apply to every study (all_studies grants and instance roles),
    # before deactivation is applied
    all_studies_roles: tuple
    all_studies_capabilities: FrozenSet[Capability]
    studies: Dict[uuid.UUID, StudyAccess] = field(default_factory=dict)

    def study(self, study_id: uuid.UUID) -> Optional[StudyAccess]:
        return self.studies.get(_as_uuid(study_id))

    def has_study(self, capability: Capability, study_id: uuid.UUID) -> bool:
        study = self.study(study_id)
        return study is not None and capability in study.capabilities

    def can_view_study(self, study_id: uuid.UUID) -> bool:
        return self.has_study(Capability.STUDY_VIEW, study_id)

    def has_global(self, capability: Capability) -> bool:
        return capability in self.instance_capabilities

    def has_any_study(self, capability: Capability) -> bool:
        """The capability on at least one study. An instance or all-studies grant counts
        even when no study exists yet: it covers studies created later."""
        if capability in self.all_studies_capabilities:
            return True
        return any(
            capability in study_access.capabilities for study_access in self.studies.values()
        )

    def has_any_study_only_suppressed(self, capability: Capability) -> bool:
        """The capability is granted on some study, but every such study is deactivated."""
        return not self.has_any_study(capability) and any(
            capability in study_access.suppressed_by_deactivation
            for study_access in self.studies.values()
        )

    def visible_study_ids(self) -> List[uuid.UUID]:
        return [
            study_id for study_id, study_access in self.studies.items() if study_access.can_view()
        ]

    def is_suppressed_by_deactivation(self, capability: Capability, study_id: uuid.UUID) -> bool:
        study = self.study(study_id)
        return study is not None and capability in study.suppressed_by_deactivation


def _as_uuid(value) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def as_naive_utc(value: Optional[datetime.datetime]) -> Optional[datetime.datetime]:
    """MedLog stores naive UTC datetimes. Accept aware ones too."""
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(datetime.UTC).replace(tzinfo=None)


def is_grant_expired(grant: GrantInput, now: datetime.datetime) -> bool:
    expires_at = as_naive_utc(grant.expires_at)
    return expires_at is not None and expires_at <= as_naive_utc(now)


def _usable_grants(
    grants: Iterable[GrantInput], study_ids: Set[uuid.UUID], now: datetime.datetime
) -> List[GrantInput]:
    usable = []
    for grant in grants:
        role = ROLES.get(grant.role)
        if role is None:
            log.warning(f"Ignoring grant {grant.grant_id}: unknown role '{grant.role}'")
            continue
        if not GrantSource.is_valid_stored(grant.source):
            # e.g. `open_access`, which only exists as a virtual grant
            log.warning(f"Ignoring grant {grant.grant_id}: invalid source '{grant.source}'")
            continue
        scope = GrantScope(grant.scope)
        if scope not in role.allowed_scopes:
            log.warning(
                f"Ignoring grant {grant.grant_id}: role '{grant.role}' can not be granted "
                f"with scope '{scope}'"
            )
            continue
        if (scope == GrantScope.STUDY) != (grant.study_id is not None):
            log.warning(
                f"Ignoring grant {grant.grant_id}: scope '{scope}' and study "
                f"'{grant.study_id}' do not fit together"
            )
            continue
        if is_grant_expired(grant, now):
            continue
        if scope == GrantScope.STUDY and _as_uuid(grant.study_id) not in study_ids:
            # the study is gone or was not loaded for this request
            continue
        usable.append(grant)
    return usable


def _assignment(grant: GrantInput) -> RoleAssignment:
    return RoleAssignment(
        role=grant.role,
        scope=GrantScope(grant.scope),
        source=grant.source,
        grant_id=grant.grant_id,
        expires_at=grant.expires_at,
        study_id=_as_uuid(grant.study_id) if grant.study_id is not None else None,
    )


@dataclass
class _RolesByScope:
    """The roles and capabilities `resolve()` collects, kept apart by the scope they apply to."""

    instance_roles: List[RoleAssignment] = field(default_factory=list)
    instance_capabilities: Set[Capability] = field(default_factory=set)
    all_studies_roles: List[RoleAssignment] = field(default_factory=list)
    all_studies_capabilities: Set[Capability] = field(default_factory=set)
    per_study_roles: Dict[uuid.UUID, List[RoleAssignment]] = field(default_factory=dict)
    per_study_capabilities: Dict[uuid.UUID, Set[Capability]] = field(default_factory=dict)


def _no_rights() -> EffectiveAccess:
    return EffectiveAccess(
        user_active=False,
        instance_roles=(),
        instance_capabilities=frozenset(),
        all_studies_roles=(),
        all_studies_capabilities=frozenset(),
        studies={},
    )


def _collect_roles_by_scope(
    usable_grants: List[GrantInput], studies: Dict[uuid.UUID, StudyState]
) -> _RolesByScope:
    collected = _RolesByScope(
        per_study_roles={study_id: [] for study_id in studies},
        per_study_capabilities={study_id: set() for study_id in studies},
    )
    for grant in usable_grants:
        role = ROLES[grant.role]
        scope = GrantScope(grant.scope)
        assignment = _assignment(grant)
        if scope == GrantScope.INSTANCE:
            collected.instance_roles.append(assignment)
            collected.instance_capabilities |= role.instance_capabilities
            # instance roles such as admin also carry study rights, on every study
            if role.study_capabilities:
                collected.all_studies_roles.append(assignment)
                collected.all_studies_capabilities |= role.study_capabilities
        elif scope == GrantScope.ALL_STUDIES:
            collected.all_studies_roles.append(assignment)
            collected.all_studies_capabilities |= role.study_capabilities
        else:
            study_id = _as_uuid(grant.study_id)
            collected.per_study_roles[study_id].append(assignment)
            collected.per_study_capabilities[study_id] |= role.study_capabilities
    return collected


def _add_all_studies_and_open_access_roles(
    collected: _RolesByScope, studies: Dict[uuid.UUID, StudyState]
) -> None:
    for study_id, study in studies.items():
        collected.per_study_roles[study_id].extend(collected.all_studies_roles)
        collected.per_study_capabilities[study_id] |= collected.all_studies_capabilities
        if study.no_permissions:
            for role_key in OPEN_ACCESS_ROLES:
                collected.per_study_roles[study_id].append(
                    RoleAssignment(
                        role=role_key,
                        scope=GrantScope.STUDY,
                        source=GrantSource.OPEN_ACCESS,
                        study_id=study_id,
                    )
                )
                collected.per_study_capabilities[study_id] |= ROLES[role_key].study_capabilities


def _is_restricting(token_scope: Optional[TokenScope]) -> bool:
    return token_scope is not None and not token_scope.is_unrestricted()


def _apply_token_scope_to_instance_and_all_studies(
    collected: _RolesByScope, token_scope: Optional[TokenScope]
) -> None:
    """Only the capabilities shrink, the role assignments stay as they are."""
    if not _is_restricting(token_scope):
        return
    preset_capabilities = TOKEN_PRESET_STUDY_CAPABILITIES[token_scope.preset]
    if preset_capabilities is not None:
        collected.all_studies_capabilities &= preset_capabilities
    if token_scope.studies is not None:
        # a token limited to some studies does not reach "all studies"
        collected.all_studies_capabilities = set()
    if token_scope.preset != TokenPreset.FULL or token_scope.studies is not None:
        # A study list says "this script works in these studies": rights over the whole
        # instance (users, grants, new studies) would reach beyond them.
        collected.instance_capabilities = set()


def _apply_token_scope_to_study(
    capabilities: Set[Capability], study_id: uuid.UUID, token_scope: Optional[TokenScope]
) -> Set[Capability]:
    if not _is_restricting(token_scope):
        return capabilities
    if token_scope.studies is not None and study_id not in token_scope.studies:
        return set()
    preset_capabilities = TOKEN_PRESET_STUDY_CAPABILITIES[token_scope.preset]
    if preset_capabilities is None:
        return capabilities
    return capabilities & preset_capabilities


def _apply_study_deactivation(
    capabilities: Set[Capability], study: StudyState
) -> Tuple[Set[Capability], Set[Capability]]:
    """Return the effective and the suppressed capabilities of the study."""
    if not study.deactivated:
        return capabilities, set()
    suppressed = capabilities & BLOCKED_WHEN_STUDY_DEACTIVATED
    return capabilities - suppressed, suppressed


def _access_to_study(
    study: StudyState,
    study_id: uuid.UUID,
    collected: _RolesByScope,
    token_scope: Optional[TokenScope],
) -> Optional[StudyAccess]:
    """`None` when nothing, not even a suppressed capability, is left on the study."""
    capabilities = _apply_token_scope_to_study(
        collected.per_study_capabilities[study_id], study_id, token_scope
    )
    capabilities, suppressed = _apply_study_deactivation(capabilities, study)
    if not capabilities and not suppressed:
        return None
    return StudyAccess(
        study_id=study_id,
        deactivated=study.deactivated,
        no_permissions=study.no_permissions,
        capabilities=frozenset(capabilities),
        suppressed_by_deactivation=frozenset(suppressed),
        roles=tuple(collected.per_study_roles[study_id]),
    )


def resolve(
    *,
    user_active: bool,
    grants: Iterable[GrantInput],
    studies: Iterable[StudyState],
    now: datetime.datetime,
    token_scope: Optional[TokenScope] = None,
) -> EffectiveAccess:
    """Follows the evaluation steps of the module docstring, in their order."""
    studies = {_as_uuid(study.id): study for study in studies}
    if not user_active:
        return _no_rights()
    usable_grants = _usable_grants(grants, set(studies), now)
    collected = _collect_roles_by_scope(usable_grants, studies)
    _add_all_studies_and_open_access_roles(collected, studies)
    _apply_token_scope_to_instance_and_all_studies(collected, token_scope)

    study_results: Dict[uuid.UUID, StudyAccess] = {}
    for study_id, study in studies.items():
        study_access = _access_to_study(study, study_id, collected, token_scope)
        if study_access is not None:
            study_results[study_id] = study_access

    return EffectiveAccess(
        user_active=True,
        instance_roles=tuple(collected.instance_roles),
        instance_capabilities=frozenset(collected.instance_capabilities),
        all_studies_roles=tuple(collected.all_studies_roles),
        all_studies_capabilities=frozenset(collected.all_studies_capabilities),
        studies=study_results,
    )


__all__ = [
    "GrantInput",
    "StudyState",
    "TokenScope",
    "TokenPreset",
    "TOKEN_PRESET_LABELS",
    "TOKEN_PRESET_STUDY_CAPABILITIES",
    "RoleAssignment",
    "StudyAccess",
    "EffectiveAccess",
    "resolve",
    "is_grant_expired",
    "is_study_capability",
    "OPEN_ACCESS_ROLES",
]
