"""Built-in roles: fixed bundles of capabilities.

Roles are not hierarchical. The rights of a user are the union of all their grants, there is no
deny. A role lists the scopes it can be granted in:

* scope `study`: the role's study capabilities apply to that one study.
* scope `all_studies`: the role's study capabilities apply to every study, including studies
  created later.
* scope `instance`: the role's instance capabilities apply, and its study capabilities apply to
  every study.

The registry is fixed in code. `check_role_registry()` runs at startup and refuses an
inconsistent registry, so a later addition can not silently break the model.
"""

from dataclasses import dataclass, field
from enum import StrEnum
import re
from typing import Dict, FrozenSet, Iterable, List, Optional

from medlogserver.access.capabilities import (
    CAPABILITIES,
    INSTANCE_CAPABILITIES,
    STUDY_CAPABILITIES,
    Capability,
    CapabilityScope,
)


class GrantScope(StrEnum):
    INSTANCE = "instance"
    STUDY = "study"
    ALL_STUDIES = "all_studies"


class GrantSource:
    """Where a grant comes from. Stored as a plain string.

    `oidc:<provider-slug>` grants are owned by the OIDC sync of that provider. `open_access` is
    virtual: it is computed for open studies and never stored.
    """

    MANUAL = "manual"
    CONFIG = "config"
    PROVISIONING = "provisioning"
    LEGACY = "legacy"
    OPEN_ACCESS = "open_access"
    OIDC_PREFIX = "oidc:"

    @classmethod
    def oidc(cls, provider_slug: str) -> str:
        return f"{cls.OIDC_PREFIX}{provider_slug}"

    @classmethod
    def is_oidc(cls, source: str) -> bool:
        return source.startswith(cls.OIDC_PREFIX)

    @classmethod
    def is_valid_stored(cls, source: str) -> bool:
        if source in (cls.MANUAL, cls.CONFIG, cls.PROVISIONING, cls.LEGACY):
            return True
        return cls.is_oidc(source) and len(source) > len(cls.OIDC_PREFIX)


class RoleKey(StrEnum):
    VIEWER = "viewer"
    INTERVIEWER = "interviewer"
    EXPORTER = "exporter"
    STUDY_ADMIN = "study_admin"
    STUDY_COORDINATOR = "study_coordinator"
    USER_MANAGER = "user_manager"
    ADMIN = "admin"


@dataclass(frozen=True)
class RoleDefinition:
    key: str
    # German, user facing
    label: str
    description: str
    allowed_scopes: FrozenSet[GrantScope]
    study_capabilities: FrozenSet[Capability] = field(default_factory=frozenset)
    instance_capabilities: FrozenSet[Capability] = field(default_factory=frozenset)

    def is_study_role(self) -> bool:
        return GrantScope.INSTANCE not in self.allowed_scopes

    def capabilities(self) -> FrozenSet[Capability]:
        return self.study_capabilities | self.instance_capabilities


_STUDY_ROLE_SCOPES = frozenset({GrantScope.STUDY, GrantScope.ALL_STUDIES})
_INSTANCE_ROLE_SCOPES = frozenset({GrantScope.INSTANCE})

BUILTIN_ROLES: List[RoleDefinition] = [
    RoleDefinition(
        key=RoleKey.VIEWER,
        label="Einsicht",
        description="Studie sehen und Daten lesen.",
        allowed_scopes=_STUDY_ROLE_SCOPES,
        study_capabilities=frozenset({Capability.STUDY_VIEW, Capability.DATA_READ}),
    ),
    RoleDefinition(
        key=RoleKey.INTERVIEWER,
        label="Interviewer:in",
        description="Studie sehen, Daten lesen und erfassen.",
        allowed_scopes=_STUDY_ROLE_SCOPES,
        study_capabilities=frozenset(
            {Capability.STUDY_VIEW, Capability.DATA_READ, Capability.DATA_WRITE}
        ),
    ),
    RoleDefinition(
        key=RoleKey.EXPORTER,
        label="Datenexport",
        description="Studie sehen, Daten lesen und exportieren.",
        allowed_scopes=_STUDY_ROLE_SCOPES,
        study_capabilities=frozenset(
            {Capability.STUDY_VIEW, Capability.DATA_READ, Capability.EXPORT_RUN}
        ),
    ),
    RoleDefinition(
        key=RoleKey.STUDY_ADMIN,
        label="Studienleitung",
        description="Alles innerhalb der Studie, auch Zugriff vergeben.",
        allowed_scopes=_STUDY_ROLE_SCOPES,
        study_capabilities=STUDY_CAPABILITIES,
    ),
    RoleDefinition(
        key=RoleKey.STUDY_COORDINATOR,
        label="Studienkoordination",
        # Holds no data capability itself, but can give any study role on any study to other
        # accounts. The description must not promise more than that: the boundary is the
        # history ("Verlauf", the audit log), not prevention (#426 review, decisions 2 and 12).
        description=(
            "Studien anlegen, klonen und einrichten, Zugriff auf alle Studien vergeben. "
            "Selbst keine Datenrechte; jede Vergabe steht im Verlauf."
        ),
        allowed_scopes=_INSTANCE_ROLE_SCOPES,
        study_capabilities=frozenset(
            {Capability.STUDY_VIEW, Capability.STUDY_CONFIGURE, Capability.ACCESS_MANAGE}
        ),
        instance_capabilities=frozenset({Capability.STUDY_CREATE}),
    ),
    RoleDefinition(
        key=RoleKey.USER_MANAGER,
        label="Benutzerverwaltung",
        # Same boundary as the study coordinator, and wider: it can also create the accounts
        # it gives study roles to. "Verlauf" is the UI's name for the audit log.
        description=(
            "Benutzerkonten verwalten, Zugriff auf alle Studien vergeben. Selbst keine "
            "Datenrechte; jede Vergabe steht im Verlauf."
        ),
        allowed_scopes=_INSTANCE_ROLE_SCOPES,
        study_capabilities=frozenset({Capability.STUDY_VIEW, Capability.ACCESS_MANAGE}),
        instance_capabilities=frozenset(
            {Capability.USER_READ, Capability.USER_MANAGE, Capability.AUDIT_READ}
        ),
    ),
    RoleDefinition(
        key=RoleKey.ADMIN,
        label="Administration",
        description="Alles.",
        allowed_scopes=_INSTANCE_ROLE_SCOPES,
        study_capabilities=STUDY_CAPABILITIES,
        instance_capabilities=INSTANCE_CAPABILITIES,
    ),
]

ROLES: Dict[str, RoleDefinition] = {role.key: role for role in BUILTIN_ROLES}

_ROLE_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class RoleRegistryError(Exception):
    pass


def get_role(key: str) -> Optional[RoleDefinition]:
    return ROLES.get(key)


def role_fits_scope(role_key: str, scope: GrantScope) -> bool:
    role = ROLES.get(role_key)
    return role is not None and scope in role.allowed_scopes


def roles_providing(capability: Capability) -> List[RoleDefinition]:
    """Roles that provide `capability` (for a study capability: on a study, directly or on all
    studies). In registry order, which goes from narrow to broad."""
    return [role for role in BUILTIN_ROLES if capability in role.capabilities()]


def check_role_registry(roles: Iterable[RoleDefinition] = None) -> None:
    """Refuse an inconsistent role registry. Runs at startup.

    * role keys are unique and well formed, every role has at least one scope
    * study capabilities are study scoped, instance capabilities instance scoped
    * a role grantable on studies holds no instance capability
    * admin holds every capability

    Whether every capability is used by a route is checked once the routes are mounted
    (`guards.check_every_capability_has_a_route`), not here.
    """
    roles = list(BUILTIN_ROLES if roles is None else roles)
    problems: List[str] = []
    seen = set()
    for role in roles:
        if role.key in seen:
            problems.append(f"role key '{role.key}' is defined twice")
        seen.add(role.key)
        if not _ROLE_KEY_PATTERN.match(role.key):
            problems.append(f"role key '{role.key}' is not of the form [a-z][a-z0-9_]*")
        if not role.allowed_scopes:
            problems.append(f"role '{role.key}' has no allowed scope")
        for capability in role.study_capabilities:
            if CAPABILITIES[capability].scope != CapabilityScope.STUDY:
                problems.append(
                    f"role '{role.key}' lists instance capability '{capability}' as study capability"
                )
        for capability in role.instance_capabilities:
            if CAPABILITIES[capability].scope != CapabilityScope.INSTANCE:
                problems.append(
                    f"role '{role.key}' lists study capability '{capability}' as instance capability"
                )
        if role.is_study_role() and role.instance_capabilities:
            problems.append(
                f"role '{role.key}' can be granted on studies but holds instance capabilities "
                f"{sorted(role.instance_capabilities)}"
            )
        if GrantScope.INSTANCE in role.allowed_scopes and len(role.allowed_scopes) > 1:
            problems.append(f"role '{role.key}' mixes the instance scope with study scopes")
    admin = next((role for role in roles if role.key == RoleKey.ADMIN), None)
    if admin is None:
        problems.append("there is no 'admin' role")
    else:
        missing = set(CAPABILITIES) - set(admin.capabilities())
        if missing:
            problems.append(f"role 'admin' lacks capabilities {sorted(missing)}")
    if problems:
        raise RoleRegistryError("The role registry is inconsistent: " + "; ".join(problems))
