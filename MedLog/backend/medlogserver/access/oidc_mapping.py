"""Group mappings of the OpenID Connect providers, translated into roles.

Every provider may configure two mappings:

* `ROLE_MAPPING`: group -> list of role keys. An instance role becomes an instance grant, a
  study role a grant on all studies. The old role names (`ADMIN_ROLE_NAME`,
  `USERMANAGER_ROLE_NAME`) are still accepted and translated, with a deprecation warning.
* `STUDY_PERMISSION_MAPPING`: study reference -> group -> list of study role keys. The old flag
  names (`is_study_viewer`, `is_study_interviewer`, `is_study_admin`) are still accepted. The
  flags of one group become one role, the highest flag wins (as in the migration of the old
  study permissions), so `is_study_viewer` alone becomes `viewer`. The study reference is a
  `Study.key`; an old display name is resolved when the database is available (see the sync).

Besides the mappings, a group named exactly like the configured `ADMIN_ROLE_NAME` or
`USERMANAGER_ROLE_NAME` grants that role without any mapping ("implicit groups"), on every
provider and in every access management mode. Bare role keys such as `admin` are no implicit
groups.

A value that is no role, or a role in a scope it can not have, is a configuration error: the
server refuses to start with a message naming provider, group and value. This module only
translates; it reads neither the database nor the settings itself.
"""

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence

from medlogserver.access.roles import ROLES, GrantScope, RoleKey, get_role

# The old study permission flags, lowest first. A group mapped to several flags gets the role of
# the highest one.
LEGACY_STUDY_FLAG_ROLES: Dict[str, RoleKey] = {
    "is_study_viewer": RoleKey.VIEWER,
    "is_study_interviewer": RoleKey.INTERVIEWER,
    "is_study_admin": RoleKey.STUDY_ADMIN,
}
_LEGACY_FLAG_ORDER: Sequence[str] = tuple(LEGACY_STUDY_FLAG_ROLES)


class OidcMappingError(ValueError):
    """A mapping value that names no role, or a role in a scope it can not have."""


@dataclass(frozen=True)
class MappedRole:
    role: RoleKey
    # `instance` or `all_studies` for ROLE_MAPPING; study mappings always give scope `study`
    scope: GrantScope


@dataclass
class ProviderMapping:
    """The translated mappings of one provider."""

    provider_name: str
    provider_slug: str
    roles_by_group: Dict[str, FrozenSet[MappedRole]] = field(default_factory=dict)
    # study reference (key, or an old display name) -> group -> study roles
    study_roles_by_reference: Dict[str, Dict[str, FrozenSet[RoleKey]]] = field(default_factory=dict)
    # group name -> role, for the groups named like the configured old role names
    implicit_roles_by_group: Dict[str, RoleKey] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    def has_explicit_mapping(self) -> bool:
        return bool(self.roles_by_group) or bool(self.study_roles_by_reference)

    def list_roles_mapped_to_study(
        self, study_key: Optional[str], study_display_name: Optional[str]
    ) -> FrozenSet[RoleKey]:
        """The study roles STUDY_PERMISSION_MAPPING gives on this study, over all groups.

        A reference names the study by its key, or by its exact display name (the old form),
        as in `oidc_sync.match_study_references`. Only this one study is known here, so a
        reference that is this study's display name and at the same time another study's key
        counts for this study, while the sync gives it to the other one. Keys are lower case
        slugs, so such a clash needs a display name written like a key of another study.
        """
        roles: set = set()
        for reference, roles_by_group in self.study_roles_by_reference.items():
            if reference not in (study_key, study_display_name):
                continue
            for group_roles in roles_by_group.values():
                roles.update(group_roles)
        return frozenset(roles)


def implicit_roles_by_group(admin_role_name: str, usermanager_role_name: str) -> Dict[str, RoleKey]:
    """The groups that grant a role without mapping. If both names are the same, admin wins."""
    implicit = {usermanager_role_name: RoleKey.USER_MANAGER}
    implicit[admin_role_name] = RoleKey.ADMIN
    return implicit


def _known_values_hint(kind: str) -> str:
    if kind == "role":
        return "Known roles: " + ", ".join(sorted(ROLES)) + "."
    study_roles = sorted(key for key, role in ROLES.items() if role.is_study_role())
    return (
        "Known study roles: "
        + ", ".join(study_roles)
        + " (or the old flags "
        + ", ".join(_LEGACY_FLAG_ORDER)
        + ")."
    )


def _error(
    provider_name: str, setting: str, group: str, value: str, problem: str
) -> OidcMappingError:
    return OidcMappingError(
        f"AUTH_OIDC_PROVIDERS: provider '{provider_name}', {setting} group '{group}': "
        f"{problem} '{value}'."
    )


def translate_role_mapping_value(
    value: str,
    *,
    provider_name: str,
    group: str,
    admin_role_name: str,
    usermanager_role_name: str,
    warnings: List[str],
) -> MappedRole:
    """One value of ROLE_MAPPING as a role with its scope."""
    setting = "ROLE_MAPPING"
    role = get_role(value)
    if role is None:
        if value == admin_role_name or value == usermanager_role_name:
            role_key = RoleKey.ADMIN if value == admin_role_name else RoleKey.USER_MANAGER
            warnings.append(
                f"AUTH_OIDC_PROVIDERS: provider '{provider_name}', ROLE_MAPPING group '{group}' "
                f"uses the old role name '{value}'. Use the role key '{role_key}' instead; the "
                f"old name is translated for now."
            )
            return MappedRole(role=role_key, scope=GrantScope.INSTANCE)
        raise OidcMappingError(
            str(_error(provider_name, setting, group, value, "unknown role"))
            + " "
            + _known_values_hint("role")
        )
    scope = GrantScope.ALL_STUDIES if role.is_study_role() else GrantScope.INSTANCE
    return MappedRole(role=RoleKey(role.key), scope=scope)


def translate_study_mapping_values(
    values: Iterable[str],
    *,
    provider_name: str,
    study_reference: str,
    group: str,
    warnings: List[str],
) -> FrozenSet[RoleKey]:
    """The values of one group in STUDY_PERMISSION_MAPPING as study roles.

    Role keys are taken as they are. Old flags become the role of the highest flag of this
    group, so a group mapped to `is_study_viewer` and `is_study_interviewer` gets
    `interviewer` only (the viewer rights are part of it).
    """
    setting = f"STUDY_PERMISSION_MAPPING study '{study_reference}',"
    roles = set()
    legacy_flags = []
    for value in values:
        if value in LEGACY_STUDY_FLAG_ROLES:
            legacy_flags.append(value)
            continue
        role = get_role(value)
        if role is None:
            raise OidcMappingError(
                str(_error(provider_name, setting, group, value, "unknown study role"))
                + " "
                + _known_values_hint("study role")
            )
        if not role.is_study_role():
            raise OidcMappingError(
                str(
                    _error(
                        provider_name,
                        setting,
                        group,
                        value,
                        "a study mapping can only give study roles, not the instance role",
                    )
                )
                + " Map it in ROLE_MAPPING instead."
            )
        roles.add(RoleKey(role.key))
    if legacy_flags:
        highest_flag = max(legacy_flags, key=_LEGACY_FLAG_ORDER.index)
        translated_role = LEGACY_STUDY_FLAG_ROLES[highest_flag]
        roles.add(translated_role)
        warnings.append(
            f"AUTH_OIDC_PROVIDERS: provider '{provider_name}', STUDY_PERMISSION_MAPPING study "
            f"'{study_reference}' group '{group}' uses the old flag(s) "
            f"{', '.join(sorted(set(legacy_flags), key=_LEGACY_FLAG_ORDER.index))}. Use the role "
            f"key '{translated_role}' instead; the flags are translated for now."
        )
    return frozenset(roles)


def translate_provider_mapping(
    *,
    provider_name: str,
    provider_slug: str,
    role_mapping: Optional[Mapping[str, Iterable[str]]],
    study_permission_mapping: Optional[Mapping[str, Mapping[str, Iterable[str]]]],
    admin_role_name: str,
    usermanager_role_name: str,
) -> ProviderMapping:
    """Translate and check both mappings of one provider. Raises `OidcMappingError`."""
    mapping = ProviderMapping(
        provider_name=provider_name,
        provider_slug=provider_slug,
        implicit_roles_by_group=implicit_roles_by_group(admin_role_name, usermanager_role_name),
    )
    for group, values in (role_mapping or {}).items():
        mapping.roles_by_group[group] = frozenset(
            translate_role_mapping_value(
                value,
                provider_name=provider_name,
                group=group,
                admin_role_name=admin_role_name,
                usermanager_role_name=usermanager_role_name,
                warnings=mapping.warnings,
            )
            for value in values
        )
    for study_reference, groups in (study_permission_mapping or {}).items():
        mapping.study_roles_by_reference[study_reference] = {
            group: translate_study_mapping_values(
                values,
                provider_name=provider_name,
                study_reference=study_reference,
                group=group,
                warnings=mapping.warnings,
            )
            for group, values in groups.items()
        }
    return mapping
