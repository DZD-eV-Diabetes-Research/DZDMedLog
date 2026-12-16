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
6. On a deactivated study, capabilities marked `blocked_when_study_deactivated` are moved from
   `capabilities` to `suppressed_by_deactivation`.
7. A token scope intersects the result: the preset limits the capabilities, a study list limits
   every source to those studies. Without token scope the request has the full rights of the
   user.
"""

from dataclasses import dataclass, field
import datetime
from enum import StrEnum
from typing import Dict, FrozenSet, Iterable, List, Optional, Set
import uuid

from medlogserver.access.capabilities import (
    BLOCKED_WHEN_STUDY_DEACTIVATED,
    Capability,
    is_study_capability,
)
from medlogserver.access.roles import ROLES, GrantScope, GrantSource, RoleKey
from medlogserver.log import get_logger

log = get_logger()

# The virtual grants every logged in user gets on an open study: work as interviewer,
# including export, as before the capability model.
OPEN_ACCESS_ROLES = (RoleKey.INTERVIEWER, RoleKey.EXPORTER)


class TokenPreset(StrEnum):
    FULL = "full"
    READ = "read"
    EXPORT = "export"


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
class TokenScope:
    """The restriction of an API token (`user_auth.scope`).

    `studies=None` means all studies, including future ones (stored as `["*"]`).
    """

    preset: TokenPreset = TokenPreset.FULL
    studies: Optional[FrozenSet[uuid.UUID]] = None

    @classmethod
    def from_json(cls, data: Optional[dict]) -> Optional["TokenScope"]:
        """Parse the stored token scope. `None` or an empty value means no restriction."""
        if not data:
            return None
        preset = TokenPreset(data.get("preset", TokenPreset.FULL))
        studies_raw = data.get("studies", ["*"])
        if studies_raw is None or "*" in studies_raw:
            studies = None
        else:
            studies = frozenset(uuid.UUID(str(value)) for value in studies_raw)
        return cls(preset=preset, studies=studies)

    def to_json(self) -> dict:
        return {
            "preset": str(self.preset),
            "studies": ["*"]
            if self.studies is None
            else sorted(str(value) for value in self.studies),
        }

    def is_unrestricted(self) -> bool:
        return self.preset == TokenPreset.FULL and self.studies is None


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


def resolve(
    *,
    user_active: bool,
    grants: Iterable[GrantInput],
    studies: Iterable[StudyState],
    now: datetime.datetime,
    token_scope: Optional[TokenScope] = None,
) -> EffectiveAccess:
    studies = {_as_uuid(study.id): study for study in studies}
    if not user_active:
        return EffectiveAccess(
            user_active=False,
            instance_roles=(),
            instance_capabilities=frozenset(),
            all_studies_roles=(),
            all_studies_capabilities=frozenset(),
            studies={},
        )

    usable = _usable_grants(grants, set(studies), now)

    instance_roles: List[RoleAssignment] = []
    instance_capabilities: Set[Capability] = set()
    all_studies_roles: List[RoleAssignment] = []
    all_studies_capabilities: Set[Capability] = set()
    per_study_roles: Dict[uuid.UUID, List[RoleAssignment]] = {study_id: [] for study_id in studies}
    per_study_capabilities: Dict[uuid.UUID, Set[Capability]] = {
        study_id: set() for study_id in studies
    }

    for grant in usable:
        role = ROLES[grant.role]
        scope = GrantScope(grant.scope)
        assignment = _assignment(grant)
        if scope == GrantScope.INSTANCE:
            instance_roles.append(assignment)
            instance_capabilities |= role.instance_capabilities
            if role.study_capabilities:
                all_studies_roles.append(assignment)
                all_studies_capabilities |= role.study_capabilities
        elif scope == GrantScope.ALL_STUDIES:
            all_studies_roles.append(assignment)
            all_studies_capabilities |= role.study_capabilities
        else:
            study_id = _as_uuid(grant.study_id)
            per_study_roles[study_id].append(assignment)
            per_study_capabilities[study_id] |= role.study_capabilities

    for study_id, study in studies.items():
        per_study_roles[study_id].extend(all_studies_roles)
        per_study_capabilities[study_id] |= all_studies_capabilities
        if study.no_permissions:
            for role_key in OPEN_ACCESS_ROLES:
                per_study_roles[study_id].append(
                    RoleAssignment(
                        role=role_key,
                        scope=GrantScope.STUDY,
                        source=GrantSource.OPEN_ACCESS,
                        study_id=study_id,
                    )
                )
                per_study_capabilities[study_id] |= ROLES[role_key].study_capabilities

    # token restriction
    preset_capabilities = None
    token_studies = None
    if token_scope is not None and not token_scope.is_unrestricted():
        preset_capabilities = TOKEN_PRESET_STUDY_CAPABILITIES[token_scope.preset]
        token_studies = token_scope.studies
        if token_scope.preset != TokenPreset.FULL:
            instance_capabilities = set()
        if preset_capabilities is not None:
            all_studies_capabilities &= preset_capabilities
        if token_studies is not None:
            # a token limited to some studies does not reach "all studies"
            all_studies_capabilities = set()

    study_results: Dict[uuid.UUID, StudyAccess] = {}
    for study_id, study in studies.items():
        capabilities = per_study_capabilities[study_id]
        if token_studies is not None and study_id not in token_studies:
            capabilities = set()
        if preset_capabilities is not None:
            capabilities = capabilities & preset_capabilities
        suppressed: Set[Capability] = set()
        if study.deactivated:
            suppressed = capabilities & BLOCKED_WHEN_STUDY_DEACTIVATED
            capabilities = capabilities - suppressed
        if not capabilities and not suppressed:
            continue
        study_results[study_id] = StudyAccess(
            study_id=study_id,
            deactivated=study.deactivated,
            no_permissions=study.no_permissions,
            capabilities=frozenset(capabilities),
            suppressed_by_deactivation=frozenset(suppressed),
            roles=tuple(per_study_roles[study_id]),
        )

    return EffectiveAccess(
        user_active=True,
        instance_roles=tuple(instance_roles),
        instance_capabilities=frozenset(instance_capabilities),
        all_studies_roles=tuple(all_studies_roles),
        all_studies_capabilities=frozenset(all_studies_capabilities),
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
