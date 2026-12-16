"""The capability resolver and the role registry, in-process.

Covers grants x scopes x open studies x deactivated studies x several roles x token presets x
expiry. The resolver is a pure function, so no server and no database are involved.
"""

import datetime
import uuid

import pytest

from medlogserver.access.capabilities import (
    CAPABILITIES,
    INSTANCE_CAPABILITIES,
    STUDY_CAPABILITIES,
    Capability,
)
from medlogserver.access.errors import role_labels_providing
from medlogserver.access.resolver import (
    GrantInput,
    StudyState,
    TokenPreset,
    TokenScope,
    resolve,
)
from medlogserver.access.roles import (
    BUILTIN_ROLES,
    GrantScope,
    GrantSource,
    RoleDefinition,
    RoleKey,
    RoleRegistryError,
    check_role_registry,
    role_fits_scope,
)

pytestmark = pytest.mark.no_live_server

NOW = datetime.datetime(2026, 12, 14, 12, 0, 0)
STUDY_A = uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001")
STUDY_B = uuid.UUID("bbbbbbbb-0000-0000-0000-000000000002")
DEACTIVATED_STUDY = uuid.UUID("dddddddd-0000-0000-0000-000000000003")
OPEN_STUDY = uuid.UUID("eeeeeeee-0000-0000-0000-000000000004")

STUDIES = [
    StudyState(STUDY_A),
    StudyState(STUDY_B),
    StudyState(DEACTIVATED_STUDY, deactivated=True),
    StudyState(OPEN_STUDY, no_permissions=True),
]
CLOSED_ACTIVE = (STUDY_A, STUDY_B)

VIEWER_CAPABILITIES = {Capability.STUDY_VIEW, Capability.DATA_READ}
INTERVIEWER_CAPABILITIES = {Capability.STUDY_VIEW, Capability.DATA_READ, Capability.DATA_WRITE}
EXPORTER_CAPABILITIES = {Capability.STUDY_VIEW, Capability.DATA_READ, Capability.EXPORT_RUN}
OPEN_STUDY_CAPABILITIES = INTERVIEWER_CAPABILITIES | {Capability.EXPORT_RUN}
BLOCKED = {Capability.DATA_WRITE, Capability.DATA_MANAGE}


def grant(role, scope=GrantScope.STUDY, study=None, source=GrantSource.MANUAL, expires_at=None):
    return GrantInput(
        role=role,
        scope=scope,
        source=source,
        study_id=study,
        expires_at=expires_at,
        grant_id=uuid.uuid4(),
    )


def run(*grants, studies=STUDIES, token=None, active=True):
    return resolve(user_active=active, grants=grants, studies=studies, now=NOW, token_scope=token)


def capabilities(access, study_id):
    study = access.study(study_id)
    return set(study.capabilities) if study else set()


# ── role registry ─────────────────────────────────────────────────────────────


def test_builtin_role_registry_is_consistent():
    check_role_registry()


def test_admin_holds_every_capability():
    admin = next(role for role in BUILTIN_ROLES if role.key == RoleKey.ADMIN)
    assert set(admin.capabilities()) == set(CAPABILITIES)


@pytest.mark.parametrize(
    "broken, message",
    [
        (
            RoleDefinition(
                key="study_thing",
                label="x",
                description="x",
                allowed_scopes=frozenset({GrantScope.STUDY}),
                study_capabilities=frozenset({Capability.STUDY_VIEW}),
                instance_capabilities=frozenset({Capability.USER_READ}),
            ),
            "holds instance capabilities",
        ),
        (
            RoleDefinition(
                key="mixed",
                label="x",
                description="x",
                allowed_scopes=frozenset({GrantScope.STUDY}),
                study_capabilities=frozenset({Capability.USER_READ}),
            ),
            "lists instance capability",
        ),
        (
            RoleDefinition(
                key="viewer",
                label="x",
                description="x",
                allowed_scopes=frozenset({GrantScope.STUDY}),
            ),
            "defined twice",
        ),
        (
            RoleDefinition(key="no_scope", label="x", description="x", allowed_scopes=frozenset()),
            "no allowed scope",
        ),
        (
            RoleDefinition(
                key="Bad-Key",
                label="x",
                description="x",
                allowed_scopes=frozenset({GrantScope.STUDY}),
            ),
            "is not of the form",
        ),
    ],
)
def test_role_registry_refuses_inconsistent_roles(broken, message):
    with pytest.raises(RoleRegistryError, match=message):
        check_role_registry(BUILTIN_ROLES + [broken])


def test_role_registry_refuses_admin_without_every_capability():
    roles = [role for role in BUILTIN_ROLES if role.key != RoleKey.ADMIN] + [
        RoleDefinition(
            key="admin",
            label="x",
            description="x",
            allowed_scopes=frozenset({GrantScope.INSTANCE}),
            instance_capabilities=INSTANCE_CAPABILITIES,
        )
    ]
    with pytest.raises(RoleRegistryError, match="lacks capabilities"):
        check_role_registry(roles)


@pytest.mark.parametrize(
    "role, scope, fits",
    [
        (RoleKey.VIEWER, GrantScope.STUDY, True),
        (RoleKey.EXPORTER, GrantScope.ALL_STUDIES, True),
        (RoleKey.STUDY_ADMIN, GrantScope.INSTANCE, False),
        (RoleKey.ADMIN, GrantScope.STUDY, False),
        (RoleKey.ADMIN, GrantScope.ALL_STUDIES, False),
        (RoleKey.USER_MANAGER, GrantScope.INSTANCE, True),
        ("no_such_role", GrantScope.STUDY, False),
    ],
)
def test_role_fits_scope(role, scope, fits):
    assert role_fits_scope(role, scope) is fits


def test_export_is_explained_with_the_roles_that_provide_it():
    assert role_labels_providing(Capability.EXPORT_RUN) == [
        "Datenexport",
        "Studienleitung",
        "Administration",
    ]
    assert role_labels_providing(Capability.ACCESS_MANAGE) == [
        "Studienleitung",
        "Studienkoordination",
        "Benutzerverwaltung",
        "Administration",
    ]


# ── study roles ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "role, expected",
    [
        (RoleKey.VIEWER, VIEWER_CAPABILITIES),
        (RoleKey.INTERVIEWER, INTERVIEWER_CAPABILITIES),
        (RoleKey.EXPORTER, EXPORTER_CAPABILITIES),
        (RoleKey.STUDY_ADMIN, set(STUDY_CAPABILITIES)),
    ],
)
def test_study_role_applies_only_to_its_study(role, expected):
    access = run(grant(role, study=STUDY_A))
    assert capabilities(access, STUDY_A) == expected
    assert access.study(STUDY_B) is None
    assert access.study(DEACTIVATED_STUDY) is None
    # the open study is reachable for everybody, independent of the grant on A
    assert capabilities(access, OPEN_STUDY) == OPEN_STUDY_CAPABILITIES
    assert access.instance_capabilities == frozenset()


@pytest.mark.parametrize(
    "role, expected",
    [
        (RoleKey.VIEWER, VIEWER_CAPABILITIES),
        (RoleKey.INTERVIEWER, INTERVIEWER_CAPABILITIES),
        (RoleKey.EXPORTER, EXPORTER_CAPABILITIES),
        (RoleKey.STUDY_ADMIN, set(STUDY_CAPABILITIES)),
    ],
)
def test_all_studies_grant_applies_to_every_study(role, expected):
    access = run(grant(role, scope=GrantScope.ALL_STUDIES))
    for study_id in CLOSED_ACTIVE:
        assert capabilities(access, study_id) == expected
    assert set(access.all_studies_capabilities) == expected
    # covers studies the user has never been granted on, including future ones
    later = uuid.uuid4()
    access = run(
        grant(role, scope=GrantScope.ALL_STUDIES),
        studies=STUDIES + [StudyState(later)],
    )
    assert capabilities(access, later) == expected


def test_global_exporter_exports_every_study():
    access = run(grant(RoleKey.EXPORTER, scope=GrantScope.ALL_STUDIES))
    for study_id in CLOSED_ACTIVE + (DEACTIVATED_STUDY, OPEN_STUDY):
        assert access.has_study(Capability.EXPORT_RUN, study_id)
    assert not access.has_any_study(Capability.DATA_MANAGE)


def test_viewer_does_not_export():
    access = run(grant(RoleKey.VIEWER, study=STUDY_A))
    assert not access.has_study(Capability.EXPORT_RUN, STUDY_A)
    assert access.has_study(Capability.DATA_READ, STUDY_A)


def test_interviewer_does_not_export():
    access = run(grant(RoleKey.INTERVIEWER, study=STUDY_A))
    assert not access.has_study(Capability.EXPORT_RUN, STUDY_A)


def test_without_grants_only_the_open_study_is_visible():
    access = run()
    assert access.visible_study_ids() == [OPEN_STUDY]
    assert not access.has_any_study(Capability.STUDY_CONFIGURE)


@pytest.mark.parametrize(
    "role, scope, capability",
    [
        (RoleKey.STUDY_COORDINATOR, GrantScope.INSTANCE, Capability.STUDY_CONFIGURE),
        (RoleKey.ADMIN, GrantScope.INSTANCE, Capability.DATA_WRITE),
        (RoleKey.EXPORTER, GrantScope.ALL_STUDIES, Capability.EXPORT_RUN),
        (RoleKey.INTERVIEWER, GrantScope.ALL_STUDIES, Capability.DATA_WRITE),
    ],
)
def test_instance_and_all_studies_grants_count_for_any_study_before_the_first_study_exists(
    role, scope, capability
):
    # A fresh installation has no study yet; the admin and the coordinator still have to be
    # able to validate patterns and create custom drugs for the studies they will create.
    access = run(grant(role, scope=scope), studies=[])
    assert access.has_any_study(capability)
    assert not access.has_any_study_only_suppressed(capability)


def test_study_grant_does_not_count_for_any_study_when_its_study_does_not_exist():
    access = run(grant(RoleKey.INTERVIEWER, study=STUDY_A), studies=[])
    assert not access.has_any_study(Capability.DATA_WRITE)


# ── instance roles ────────────────────────────────────────────────────────────


def test_admin_has_everything_on_every_study():
    access = run(grant(RoleKey.ADMIN, scope=GrantScope.INSTANCE))
    assert access.instance_capabilities == INSTANCE_CAPABILITIES
    for study_id in CLOSED_ACTIVE + (OPEN_STUDY,):
        assert capabilities(access, study_id) == set(STUDY_CAPABILITIES)


def test_study_coordinator_configures_every_study_without_data():
    access = run(grant(RoleKey.STUDY_COORDINATOR, scope=GrantScope.INSTANCE))
    assert access.instance_capabilities == frozenset({Capability.STUDY_CREATE})
    for study_id in CLOSED_ACTIVE:
        assert capabilities(access, study_id) == {
            Capability.STUDY_VIEW,
            Capability.STUDY_CONFIGURE,
            Capability.ACCESS_MANAGE,
        }
        assert not access.has_study(Capability.STUDY_OPEN_ACCESS, study_id)
    assert not access.has_global(Capability.ACCESS_GRANT_GLOBAL)


def test_user_manager_has_no_data_and_no_export():
    access = run(grant(RoleKey.USER_MANAGER, scope=GrantScope.INSTANCE))
    assert access.instance_capabilities == frozenset(
        {Capability.USER_READ, Capability.USER_MANAGE, Capability.AUDIT_READ}
    )
    for study_id in CLOSED_ACTIVE:
        assert capabilities(access, study_id) == {Capability.STUDY_VIEW, Capability.ACCESS_MANAGE}
    assert not access.has_global(Capability.ACCESS_GRANT_GLOBAL)


def test_roles_giving_study_access_without_data_rights_point_to_the_history():
    # Such a role can still hand data rights to other accounts, so its description must say
    # where that shows up instead of promising that it has nothing to do with data. The UI
    # calls the audit log "Verlauf".
    roles_without_data_rights = [
        role
        for role in BUILTIN_ROLES
        if Capability.ACCESS_MANAGE in role.capabilities()
        and Capability.DATA_READ not in role.capabilities()
    ]
    assert {role.key for role in roles_without_data_rights} == {
        RoleKey.STUDY_COORDINATOR,
        RoleKey.USER_MANAGER,
    }
    for role in roles_without_data_rights:
        assert role.description.endswith(
            "Selbst keine Datenrechte; jede Vergabe steht im Verlauf."
        ), role.key


def test_open_study_access_applies_to_user_manager_and_coordinator_too():
    for role in (RoleKey.USER_MANAGER, RoleKey.STUDY_COORDINATOR):
        access = run(grant(role, scope=GrantScope.INSTANCE))
        assert OPEN_STUDY_CAPABILITIES <= capabilities(access, OPEN_STUDY)


# ── union of several grants ───────────────────────────────────────────────────


def test_rights_are_the_union_of_all_grants():
    access = run(
        grant(RoleKey.VIEWER, study=STUDY_A),
        grant(RoleKey.EXPORTER, study=STUDY_A),
        grant(RoleKey.INTERVIEWER, study=STUDY_B),
    )
    assert capabilities(access, STUDY_A) == EXPORTER_CAPABILITIES
    assert capabilities(access, STUDY_B) == INTERVIEWER_CAPABILITIES


def test_study_grant_and_all_studies_grant_add_up():
    access = run(
        grant(RoleKey.INTERVIEWER, study=STUDY_A),
        grant(RoleKey.EXPORTER, scope=GrantScope.ALL_STUDIES),
    )
    assert capabilities(access, STUDY_A) == INTERVIEWER_CAPABILITIES | EXPORTER_CAPABILITIES
    assert capabilities(access, STUDY_B) == EXPORTER_CAPABILITIES


def test_same_role_from_two_sources_is_reported_twice():
    access = run(
        grant(RoleKey.INTERVIEWER, study=STUDY_A, source=GrantSource.MANUAL),
        grant(RoleKey.INTERVIEWER, study=STUDY_A, source=GrantSource.oidc("keycloak")),
    )
    sources = sorted(assignment.source for assignment in access.study(STUDY_A).roles)
    assert sources == ["manual", "oidc:keycloak"]
    assert capabilities(access, STUDY_A) == INTERVIEWER_CAPABILITIES


def test_study_roles_name_where_they_come_from():
    access = run(
        grant(RoleKey.VIEWER, study=STUDY_A),
        grant(RoleKey.EXPORTER, scope=GrantScope.ALL_STUDIES),
        grant(RoleKey.USER_MANAGER, scope=GrantScope.INSTANCE),
    )
    roles = {(assignment.role, assignment.scope) for assignment in access.study(STUDY_A).roles}
    assert roles == {
        ("viewer", GrantScope.STUDY),
        ("exporter", GrantScope.ALL_STUDIES),
        ("user_manager", GrantScope.INSTANCE),
    }
    assert [assignment.role for assignment in access.instance_roles] == ["user_manager"]


# ── open studies ──────────────────────────────────────────────────────────────


def test_open_study_gives_every_user_interviewer_and_export():
    access = run()
    assert capabilities(access, OPEN_STUDY) == OPEN_STUDY_CAPABILITIES
    roles = access.study(OPEN_STUDY).roles
    assert {(assignment.role, assignment.source) for assignment in roles} == {
        ("interviewer", GrantSource.OPEN_ACCESS),
        ("exporter", GrantSource.OPEN_ACCESS),
    }


def test_open_study_does_not_give_study_admin_rights():
    access = run()
    for capability in (
        Capability.DATA_MANAGE,
        Capability.STUDY_CONFIGURE,
        Capability.STUDY_OPEN_ACCESS,
        Capability.ACCESS_MANAGE,
    ):
        assert not access.has_study(capability, OPEN_STUDY)


def test_explicit_viewer_grant_can_not_restrict_on_an_open_study():
    access = run(grant(RoleKey.VIEWER, study=OPEN_STUDY))
    assert capabilities(access, OPEN_STUDY) == OPEN_STUDY_CAPABILITIES


def test_study_admin_on_open_study_keeps_all_study_capabilities():
    access = run(grant(RoleKey.STUDY_ADMIN, study=OPEN_STUDY))
    assert capabilities(access, OPEN_STUDY) == set(STUDY_CAPABILITIES)


def test_deactivated_user_has_no_rights_at_all():
    access = run(grant(RoleKey.ADMIN, scope=GrantScope.INSTANCE), active=False)
    assert access.studies == {}
    assert access.instance_capabilities == frozenset()
    assert not access.user_active


# ── deactivated studies ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "grants, granted",
    [
        ([grant(RoleKey.INTERVIEWER, study=DEACTIVATED_STUDY)], INTERVIEWER_CAPABILITIES),
        ([grant(RoleKey.STUDY_ADMIN, study=DEACTIVATED_STUDY)], set(STUDY_CAPABILITIES)),
        ([grant(RoleKey.ADMIN, scope=GrantScope.INSTANCE)], set(STUDY_CAPABILITIES)),
        ([grant(RoleKey.EXPORTER, study=DEACTIVATED_STUDY)], EXPORTER_CAPABILITIES),
    ],
)
def test_deactivated_study_suppresses_data_changes_for_everybody(grants, granted):
    access = run(*grants)
    study = access.study(DEACTIVATED_STUDY)
    assert set(study.capabilities) == granted - BLOCKED
    assert set(study.suppressed_by_deactivation) == granted & BLOCKED
    assert study.deactivated
    # reading, exporting and configuring (which carries the reactivation) stay possible
    assert access.is_suppressed_by_deactivation(Capability.DATA_WRITE, DEACTIVATED_STUDY) == (
        Capability.DATA_WRITE in granted
    )


def test_open_deactivated_study_keeps_reading_and_export_but_suppresses_data_write():
    access = run(studies=[StudyState(OPEN_STUDY, no_permissions=True, deactivated=True)])
    study = access.study(OPEN_STUDY)
    assert set(study.capabilities) == {
        Capability.STUDY_VIEW,
        Capability.DATA_READ,
        Capability.EXPORT_RUN,
    }
    assert set(study.suppressed_by_deactivation) == {Capability.DATA_WRITE}


def test_deactivated_study_stays_hidden_without_grant():
    assert run().study(DEACTIVATED_STUDY) is None


# ── expiry ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "expires_at, effective",
    [
        (None, True),
        (NOW + datetime.timedelta(seconds=1), True),
        (NOW, False),
        (NOW - datetime.timedelta(days=1), False),
        # aware datetimes are compared in UTC
        (
            datetime.datetime(
                2026, 12, 14, 13, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=1))
            ),
            True,
        ),
        (
            datetime.datetime(
                2026, 12, 14, 12, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=1))
            ),
            False,
        ),
    ],
)
def test_expired_grants_are_ignored(expires_at, effective):
    access = run(grant(RoleKey.INTERVIEWER, study=STUDY_A, expires_at=expires_at))
    assert access.has_study(Capability.DATA_WRITE, STUDY_A) is effective


def test_expired_instance_grant_is_ignored():
    access = run(
        grant(
            RoleKey.ADMIN,
            scope=GrantScope.INSTANCE,
            expires_at=NOW - datetime.timedelta(minutes=1),
        )
    )
    assert access.instance_capabilities == frozenset()
    assert access.study(STUDY_A) is None


def test_expiry_is_reported_with_the_role():
    expires = NOW + datetime.timedelta(days=3)
    access = run(grant(RoleKey.VIEWER, study=STUDY_A, expires_at=expires))
    assert access.study(STUDY_A).roles[0].expires_at == expires


# ── malformed grants ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad",
    [
        grant("no_such_role", study=STUDY_A),
        grant(RoleKey.ADMIN, scope=GrantScope.STUDY, study=STUDY_A),
        grant(RoleKey.STUDY_ADMIN, scope=GrantScope.INSTANCE),
        grant(RoleKey.VIEWER, scope=GrantScope.STUDY, study=None),
        grant(RoleKey.VIEWER, scope=GrantScope.ALL_STUDIES, study=STUDY_A),
        grant(RoleKey.VIEWER, study=uuid.uuid4()),  # study not loaded or deleted
        grant(RoleKey.VIEWER, study=STUDY_A, source=GrantSource.OPEN_ACCESS),  # virtual only
        grant(RoleKey.VIEWER, study=STUDY_A, source="oidc:"),  # provider slug missing
        grant(RoleKey.VIEWER, study=STUDY_A, source="somewhere"),
    ],
)
def test_malformed_grants_are_ignored(bad):
    access = run(bad)
    assert access.study(STUDY_A) is None
    assert access.instance_capabilities == frozenset()


# ── token presets ─────────────────────────────────────────────────────────────


def test_no_token_scope_means_full_rights():
    admin = grant(RoleKey.ADMIN, scope=GrantScope.INSTANCE)
    plain = run(admin)
    full = run(admin, token=TokenScope())
    assert plain == full


@pytest.mark.parametrize(
    "preset, role, expected",
    [
        (TokenPreset.READ, RoleKey.STUDY_ADMIN, VIEWER_CAPABILITIES),
        (TokenPreset.READ, RoleKey.EXPORTER, VIEWER_CAPABILITIES),
        (TokenPreset.EXPORT, RoleKey.STUDY_ADMIN, EXPORTER_CAPABILITIES),
        (TokenPreset.EXPORT, RoleKey.INTERVIEWER, VIEWER_CAPABILITIES),
        (TokenPreset.EXPORT, RoleKey.EXPORTER, EXPORTER_CAPABILITIES),
        (TokenPreset.FULL, RoleKey.INTERVIEWER, INTERVIEWER_CAPABILITIES),
    ],
)
def test_token_preset_intersects_the_user_rights(preset, role, expected):
    access = run(grant(role, study=STUDY_A), token=TokenScope(preset=preset))
    assert capabilities(access, STUDY_A) == expected


@pytest.mark.parametrize("preset", [TokenPreset.READ, TokenPreset.EXPORT])
def test_restricted_token_never_carries_instance_capabilities(preset):
    access = run(grant(RoleKey.ADMIN, scope=GrantScope.INSTANCE), token=TokenScope(preset=preset))
    assert access.instance_capabilities == frozenset()
    assert capabilities(access, STUDY_A) <= EXPORTER_CAPABILITIES


def test_full_token_limited_to_studies_loses_instance_capabilities():
    access = run(
        grant(RoleKey.ADMIN, scope=GrantScope.INSTANCE),
        token=TokenScope(preset=TokenPreset.FULL, studies=frozenset({STUDY_A})),
    )
    assert access.instance_capabilities == frozenset()
    assert capabilities(access, STUDY_A) == set(STUDY_CAPABILITIES)
    assert access.study(STUDY_B) is None


def test_token_study_list_limits_every_source():
    access = run(
        grant(RoleKey.EXPORTER, scope=GrantScope.ALL_STUDIES),
        grant(RoleKey.INTERVIEWER, study=STUDY_B),
        token=TokenScope(preset=TokenPreset.EXPORT, studies=frozenset({STUDY_A})),
    )
    assert capabilities(access, STUDY_A) == EXPORTER_CAPABILITIES
    assert access.study(STUDY_B) is None
    # the open study is a source too
    assert access.study(OPEN_STUDY) is None
    assert access.all_studies_capabilities == frozenset()


def test_token_preset_applies_to_open_study_access():
    access = run(token=TokenScope(preset=TokenPreset.READ))
    assert capabilities(access, OPEN_STUDY) == VIEWER_CAPABILITIES


def test_token_scope_survives_json_unchanged_and_refuses_unknown_presets():
    assert TokenScope.from_json(None) is None
    assert TokenScope.from_json({}) is None
    assert TokenScope.from_json({"preset": "read"}) == TokenScope(preset=TokenPreset.READ)
    scope = TokenScope.from_json({"preset": "export", "studies": [str(STUDY_B), str(STUDY_A)]})
    assert scope == TokenScope(preset=TokenPreset.EXPORT, studies=frozenset({STUDY_A, STUDY_B}))
    assert TokenScope.from_json(scope.to_json()) == scope
    assert TokenScope.from_json({"preset": "full", "studies": ["*"]}).is_unrestricted()
    with pytest.raises(ValueError):
        TokenScope.from_json({"preset": "everything"})
