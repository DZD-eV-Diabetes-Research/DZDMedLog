"""The grants an OpenID Connect provider owns, brought in line with the groups of a user.

At every login through provider P (and after a token refresh, if enabled), the sync compares

* desired: what the mappings of P and the implicit groups give for the groups the provider
  reports now, with
* existing: the stored grants with source `oidc:<P>`, plus the user's `legacy` grants (grants
  the migration from the old rights could not attribute to manual work),

creates the missing grants, deletes the surplus and writes one `oidc_sync` audit event with the
difference, all in one transaction. Grants of every other source (manual, config, provisioning,
other providers) are never touched, so the same role may exist twice from different sources.

Legacy grants: one the mapping of P still gives is taken over as `oidc:<P>`. One it no longer
gives is deleted only when P is the only provider that could have given it (recorded by the
migration in its `migrated` event); with several such providers it stays until removed by hand,
because the other providers may still give it.

Safe rule: when the provider sends no groups claim at all, nothing changes (a warning is
logged). Only a present claim, even an empty list, takes rights away. A provider that
misconfigures its claims must not lock everybody out.
"""

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple
import uuid

from medlogserver.access.oidc_mapping import ProviderMapping
from medlogserver.access.roles import GrantScope, GrantSource
from medlogserver.log import get_logger
from medlogserver.model.access_grant import AccessAuditEvent, AuditAction, AuditActorKind
from medlogserver.model.study import StudyCreate, study_key_is_valid

log = get_logger()


@dataclass(frozen=True)
class GrantKey:
    """What a grant gives, independent of its source."""

    role: str
    scope: str
    study_id: Optional[uuid.UUID] = None


@dataclass(frozen=True)
class ExistingGrant:
    grant_id: uuid.UUID
    key: GrantKey
    source: str
    # Legacy grants only: the providers whose mappings could have given it, as the migration
    # recorded them. None when no record exists.
    legacy_providers: Optional[FrozenSet[str]] = None


@dataclass(frozen=True)
class StudyReferenceTarget:
    study_id: uuid.UUID
    key: str
    display_name: Optional[str]


@dataclass
class SyncPlan:
    to_create: List[GrantKey] = field(default_factory=list)
    to_delete: List[ExistingGrant] = field(default_factory=list)
    # legacy grants taken over: deleted, and created again with the provider as source
    to_adopt: List[ExistingGrant] = field(default_factory=list)

    def changes_anything(self) -> bool:
        return bool(self.to_create or self.to_delete or self.to_adopt)


# (provider, reference, study of the key, study of the display name) already reported, so the
# error comes once per process and not at every login.
_reported_ambiguous_references: Set[Tuple[str, str, uuid.UUID, uuid.UUID]] = set()


def match_study_references(
    references: Iterable[str], studies: Sequence[StudyReferenceTarget], provider_name: str
) -> Tuple[Dict[str, uuid.UUID], List[str], List[str]]:
    """Find the study of every mapping reference: by `Study.key` first, then by exact display
    name (the old form). Returns the matches, the references matched by display name, and the
    references matching nothing."""
    by_key = {study.key: study for study in studies}
    by_display_name = {study.display_name: study for study in studies}
    matches: Dict[str, uuid.UUID] = {}
    matched_by_display_name: List[str] = []
    unmatched: List[str] = []
    for reference in references:
        if reference in by_key:
            matches[reference] = by_key[reference].study_id
            if reference in by_display_name:
                report_reference_naming_two_studies(
                    provider_name, reference, by_key[reference], by_display_name[reference]
                )
        elif reference in by_display_name:
            matches[reference] = by_display_name[reference].study_id
            matched_by_display_name.append(reference)
        else:
            unmatched.append(reference)
    return matches, matched_by_display_name, unmatched


def report_reference_naming_two_studies(
    provider_name: str,
    reference: str,
    study_of_key: StudyReferenceTarget,
    study_of_display_name: StudyReferenceTarget,
) -> None:
    """Log a reference that is the key of one study and the display name of another. The key
    wins, as documented. But the migration derived the keys from display names, so a mapping
    written by display name before it may now name another, older study by its key and move
    the rights there without anybody noticing."""
    if study_of_key.study_id == study_of_display_name.study_id:
        return
    report = (provider_name, reference, study_of_key.study_id, study_of_display_name.study_id)
    if report in _reported_ambiguous_references:
        return
    _reported_ambiguous_references.add(report)
    log.error(
        f"OIDC provider '{provider_name}': STUDY_PERMISSION_MAPPING refers to '{reference}', "
        f"which is the key of the study '{study_of_key.display_name}' and the display name of "
        f"the study '{study_of_display_name.display_name}' (key "
        f"'{study_of_display_name.key}'). The mapping gives its roles on the study with the "
        f"key '{study_of_key.key}'. If the other study is meant, refer to it by its key "
        f"'{study_of_display_name.key}'."
    )


def desired_grant_keys(
    mapping: ProviderMapping,
    groups: Iterable[str],
    study_ids_by_reference: Dict[str, uuid.UUID],
) -> Set[GrantKey]:
    """The grants provider and mappings give for these groups."""
    groups = set(groups)
    desired: Set[GrantKey] = set()
    for group, role in mapping.implicit_roles_by_group.items():
        if group in groups:
            desired.add(GrantKey(role=role, scope=GrantScope.INSTANCE))
    for group, mapped_roles in mapping.roles_by_group.items():
        if group in groups:
            desired.update(
                GrantKey(role=mapped.role, scope=mapped.scope) for mapped in mapped_roles
            )
    for reference, roles_by_group in mapping.study_roles_by_reference.items():
        study_id = study_ids_by_reference.get(reference)
        if study_id is None:
            continue
        for group, roles in roles_by_group.items():
            if group in groups:
                desired.update(
                    GrantKey(role=role, scope=GrantScope.STUDY, study_id=study_id) for role in roles
                )
    return desired


def plan_sync(
    provider_slug: str, desired: Set[GrantKey], existing: Iterable[ExistingGrant]
) -> SyncPlan:
    """What to create, delete and take over so that the grants of the provider match
    `desired`. `existing` holds the user's grants of this provider and the legacy grants."""
    provider_source = GrantSource.oidc(provider_slug)
    plan = SyncPlan()
    held_by_provider: Set[GrantKey] = set()
    legacy_grants: List[ExistingGrant] = []
    for grant in existing:
        if grant.source == provider_source:
            if grant.key in desired:
                held_by_provider.add(grant.key)
            else:
                plan.to_delete.append(grant)
        elif grant.source == GrantSource.LEGACY:
            legacy_grants.append(grant)
    for grant in legacy_grants:
        if not _provider_may_reconcile(grant, provider_slug):
            continue
        if grant.key in desired and grant.key not in held_by_provider:
            plan.to_adopt.append(grant)
            held_by_provider.add(grant.key)
        elif grant.key in desired or _provider_alone_could_give(grant, provider_slug):
            plan.to_delete.append(grant)
    # A stable order, so the audit details read the same for the same change.
    plan.to_create = sorted(desired - held_by_provider, key=_grant_key_order)
    plan.to_delete.sort(key=lambda grant: (_grant_key_order(grant.key), grant.source))
    plan.to_adopt.sort(key=lambda grant: _grant_key_order(grant.key))
    return plan


def _grant_key_order(key: GrantKey) -> Tuple[str, str, str]:
    return (key.scope, key.role, str(key.study_id or ""))


def _provider_may_reconcile(grant: ExistingGrant, provider_slug: str) -> bool:
    return grant.legacy_providers is None or provider_slug in grant.legacy_providers


def _provider_alone_could_give(grant: ExistingGrant, provider_slug: str) -> bool:
    return grant.legacy_providers is None or grant.legacy_providers == {provider_slug}


def describe_grant_keys(
    keys: Iterable[GrantKey], study_keys_by_id: Dict[uuid.UUID, str]
) -> List[Dict[str, Optional[str]]]:
    """Grant keys for the audit details, with the study key instead of the id."""
    return [
        {
            "role": key.role,
            "scope": key.scope,
            "study_key": study_keys_by_id.get(key.study_id) if key.study_id else None,
        }
        for key in keys
    ]


# Mapping references that matched a study only by its display name, already warned about in
# this process (the warning would otherwise repeat at every login).
_warned_display_name_references: Set[Tuple[str, str]] = set()


def all_groups_of(mapping: ProviderMapping) -> Set[str]:
    """Every group name the mappings of the provider and the implicit groups know."""
    groups = set(mapping.implicit_roles_by_group) | set(mapping.roles_by_group)
    for roles_by_group in mapping.study_roles_by_reference.values():
        groups.update(roles_by_group)
    return groups


def references_given_to(mapping: ProviderMapping, groups: Iterable[str]) -> List[str]:
    """The study references on which these groups give at least one role."""
    groups = set(groups)
    return [
        reference
        for reference, roles_by_group in mapping.study_roles_by_reference.items()
        if any(group in groups and roles for group, roles in roles_by_group.items())
    ]


async def list_study_reference_targets(study_crud) -> List[StudyReferenceTarget]:
    return [
        StudyReferenceTarget(study_id=study_id, key=key, display_name=display_name)
        for study_id, key, display_name in await study_crud.list_ids_keys_and_names()
    ]


async def resolve_mapped_studies(
    mapping: ProviderMapping, groups: Iterable[str], study_crud, auto_create_studies: bool
) -> Tuple[Dict[str, uuid.UUID], Dict[uuid.UUID, str]]:
    """The study id of every reference in the study mapping of the provider, and the key of
    every study.

    With `auto_create_studies`, a reference that matches no study creates one, but only when
    these groups give a role on it (the first login that needs it): a reference that is a
    valid key becomes the key, any other one the display name (the key is then derived). The
    creation is recorded as a `study_created` audit event."""
    studies = await list_study_reference_targets(study_crud)
    references = list(mapping.study_roles_by_reference)
    matches, matched_by_display_name, unmatched = match_study_references(
        references, studies, mapping.provider_name
    )
    study_keys_by_id = {study.study_id: study.key for study in studies}
    for reference in matched_by_display_name:
        if (mapping.provider_slug, reference) not in _warned_display_name_references:
            _warned_display_name_references.add((mapping.provider_slug, reference))
            log.warning(
                f"OIDC provider '{mapping.provider_name}': STUDY_PERMISSION_MAPPING refers to the "
                f"study '{reference}' by its display name. Use its key "
                f"'{study_keys_by_id[matches[reference]]}' instead, a renamed study would lose "
                f"its mapping."
            )
    needed_references = set(references_given_to(mapping, groups))
    for reference in unmatched:
        if reference not in needed_references:
            continue
        if not auto_create_studies:
            log.warning(
                f"OIDC provider '{mapping.provider_name}': STUDY_PERMISSION_MAPPING refers to "
                f"'{reference}', which is neither the key nor the name of a study. Skipped. Set "
                f"AUTO_CREATE_STUDY_FROM_MAPPING=true to create it automatically."
            )
            continue
        if study_key_is_valid(reference):
            study_create = StudyCreate(display_name=reference, key=reference)
        else:
            study_create = StudyCreate(display_name=reference)
        creation_event = AccessAuditEvent(
            actor_kind=AuditActorKind.OIDC_SYNC,
            action=AuditAction.STUDY_CREATED,
            details={"provider": mapping.provider_slug},
        )
        study = await study_crud.create_with_audit_event(study_create, creation_event)
        log.info(
            f"AUTO_CREATE_STUDY_FROM_MAPPING: created study '{study.display_name}' with key "
            f"'{study.key}' for OIDC provider '{mapping.provider_name}'"
        )
        matches[reference] = study.id
        study_keys_by_id[study.id] = study.key
    return matches, study_keys_by_id


def sync_audit_events(
    user, mapping: ProviderMapping, plan: SyncPlan, study_keys_by_id, trigger: str
) -> List[AccessAuditEvent]:
    """One `oidc_sync` event per study the sync changed (with `study_id`, so the study's own
    audit view shows it) and one for instance and all-studies roles."""
    study_ids = {grant_key.study_id for grant_key in plan.to_create}
    study_ids |= {grant.key.study_id for grant in plan.to_delete + plan.to_adopt}
    events = []
    for study_id in sorted(study_ids, key=lambda value: str(value or "")):
        created = [key for key in plan.to_create if key.study_id == study_id]
        adopted = [grant.key for grant in plan.to_adopt if grant.key.study_id == study_id]
        deleted = [grant for grant in plan.to_delete if grant.key.study_id == study_id]
        events.append(
            AccessAuditEvent(
                actor_kind=AuditActorKind.OIDC_SYNC,
                action=AuditAction.OIDC_SYNC,
                target_user_id=user.id,
                study_id=study_id,
                source=GrantSource.oidc(mapping.provider_slug),
                details={
                    "user_name": user.user_name,
                    "provider": mapping.provider_slug,
                    "trigger": trigger,
                    "study_key": study_keys_by_id.get(study_id) if study_id else None,
                    "added": describe_grant_keys(created, study_keys_by_id),
                    "removed": [
                        {**described, "source": grant.source}
                        for grant, described in zip(
                            deleted,
                            describe_grant_keys([grant.key for grant in deleted], study_keys_by_id),
                        )
                    ],
                    "taken_over_from_legacy": describe_grant_keys(adopted, study_keys_by_id),
                },
            )
        )
    return events


async def sync_provider_grants_of_user(
    user,
    groups: Optional[List[str]],
    mapping: ProviderMapping,
    *,
    grant_crud,
    audit_crud,
    study_crud,
    auto_create_studies: bool,
    trigger: str,
) -> Optional[SyncPlan]:
    """Bring the grants of `mapping`'s provider in line with `groups`, in one transaction.

    `groups` None means the provider sent no groups claim: nothing changes. `trigger` (`login`
    or `token_refresh`) is recorded in the audit events. Returns what this call changed (a
    parallel request may have applied part of the plan first), or None when the claim was
    missing.
    """
    if groups is None:
        log.warning(
            f"OIDC provider '{mapping.provider_name}' sent no groups claim for user "
            f"'{user.user_name}' ({trigger}). Rights from this provider stay as they are."
        )
        return None
    study_ids_by_reference, study_keys_by_id = await resolve_mapped_studies(
        mapping, groups, study_crud, auto_create_studies
    )
    provider_source = GrantSource.oidc(mapping.provider_slug)
    legacy_providers_by_key = await audit_crud.map_providers_of_legacy_grants(user.id)
    existing = [
        ExistingGrant(
            grant_id=grant.id,
            key=GrantKey(role=grant.role, scope=grant.scope, study_id=grant.study_id),
            source=grant.source,
            legacy_providers=legacy_providers_by_key.get((grant.role, grant.scope, grant.study_id))
            if grant.source == GrantSource.LEGACY
            else None,
        )
        for grant in await grant_crud.list_of_user_with_sources(
            user.id, [provider_source, GrantSource.LEGACY]
        )
    ]
    desired = desired_grant_keys(mapping, groups, study_ids_by_reference)
    plan = plan_sync(mapping.provider_slug, desired, existing)
    if not plan.changes_anything():
        return plan
    applied = SyncPlan()

    def events_for_applied_changes(created_keys, deleted_ids):
        # Another request of the same user may have applied part of the plan first.
        applied.to_create = [
            key for key in plan.to_create if (key.role, key.scope, key.study_id) in created_keys
        ]
        applied.to_delete = [grant for grant in plan.to_delete if grant.grant_id in deleted_ids]
        applied.to_adopt = [grant for grant in plan.to_adopt if grant.grant_id in deleted_ids]
        if not applied.changes_anything():
            return []
        return sync_audit_events(user, mapping, applied, study_keys_by_id, trigger)

    await grant_crud.apply_oidc_sync(
        user_id=user.id,
        source=provider_source,
        keys_to_create=plan.to_create + [grant.key for grant in plan.to_adopt],
        grant_ids_to_delete=[grant.grant_id for grant in plan.to_delete + plan.to_adopt],
        events_for_applied_changes=events_for_applied_changes,
    )
    if applied.changes_anything():
        log.info(
            f"OIDC sync of user '{user.user_name}' with provider '{mapping.provider_slug}' "
            f"({trigger}): {len(applied.to_create)} added, {len(applied.to_delete)} removed, "
            f"{len(applied.to_adopt)} taken over from the migration"
        )
    return applied


async def release_grants_of_removed_providers(
    grant_crud, study_crud, mappings: Sequence[ProviderMapping]
) -> int:
    """At startup: grants of a provider that is no longer configured (removed or renamed)
    become `legacy`. Nobody would sync them any more; as `legacy` they stay effective, show up
    in the access report and can be revoked by hand. The audit event records which configured
    providers could give the grant; only those take it over or remove it at the next login
    (as for the grants of the migration). Returns how many grants changed."""
    known_sources = [GrantSource.oidc(mapping.provider_slug) for mapping in mappings]
    rows = await grant_crud.list_oidc_grants_of_other_providers_with_holders(known_sources)
    if not rows:
        return 0
    studies = await list_study_reference_targets(study_crud)
    everything_each_provider_gives = {
        mapping.provider_slug: desired_grant_keys(
            mapping,
            all_groups_of(mapping),
            match_study_references(
                mapping.study_roles_by_reference, studies, mapping.provider_name
            )[0],
        )
        for mapping in mappings
    }
    changes = []
    for grant, holder in rows:
        key = GrantKey(role=grant.role, scope=grant.scope, study_id=grant.study_id)
        providers = sorted(
            slug for slug, given in everything_each_provider_gives.items() if key in given
        )
        log.warning(
            f"Grant '{grant.role}' ({grant.scope}) of user '{holder.user_name}' came from the "
            f"OpenID Connect provider '{grant.source}', which is no longer configured (renamed "
            f"or removed). It is kept with source '{GrantSource.LEGACY}'."
        )
        event = AccessAuditEvent(
            actor_kind=AuditActorKind.SYSTEM,
            action=AuditAction.GRANT_SOURCE_CHANGED,
            target_user_id=grant.user_id,
            study_id=grant.study_id,
            role=grant.role,
            scope=grant.scope,
            source=GrantSource.LEGACY,
            details={
                "grant_id": str(grant.id),
                "user_name": holder.user_name,
                "previous_source": grant.source,
                "reason": "provider_not_configured",
                "oidc_providers": providers,
            },
        )
        changes.append((grant, GrantSource.LEGACY, event))
    await grant_crud.change_sources_with_audit_events(changes)
    return len(changes)
