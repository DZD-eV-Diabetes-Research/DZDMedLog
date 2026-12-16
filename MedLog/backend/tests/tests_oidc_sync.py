"""The OIDC grant sync: what it plans for which groups, and how it stores the result.

In-process. The login flow against the OIDC mock is covered in `tests_oidc_mapping.py`.
"""

import asyncio
import logging
import uuid

import pytest

from isolated_db import isolated_db  # noqa: F401
from medlogserver.access.oidc_mapping import translate_provider_mapping
from medlogserver.access.oidc_sync import (
    ExistingGrant,
    GrantKey,
    StudyReferenceTarget,
    desired_grant_keys,
    match_study_references,
    plan_sync,
    release_grants_of_removed_providers,
    sync_provider_grants_of_user,
)
from medlogserver.access.roles import GrantScope, RoleKey

pytestmark = pytest.mark.no_live_server

PROVIDER = "idp-one"
PROVIDER_SOURCE = f"oidc:{PROVIDER}"
STUDY_A = uuid.uuid4()
STUDY_B = uuid.uuid4()


def mapping(role_mapping=None, study_permission_mapping=None):
    return translate_provider_mapping(
        provider_name="IdP One",
        provider_slug=PROVIDER,
        role_mapping=role_mapping,
        study_permission_mapping=study_permission_mapping,
        admin_role_name="medlog-admin",
        usermanager_role_name="medlog-user-manager",
    )


def existing(role, scope, study_id=None, source=PROVIDER_SOURCE, legacy_providers=None):
    return ExistingGrant(
        grant_id=uuid.uuid4(),
        key=GrantKey(role=role, scope=scope, study_id=study_id),
        source=source,
        legacy_providers=legacy_providers,
    )


# ── what the groups give ──────────────────────────────────────────────────────


def test_groups_give_implicit_roles_mapped_roles_and_study_roles():
    provider_mapping = mapping(
        role_mapping={"exporters": ["exporter"], "coordination": ["study_coordinator"]},
        study_permission_mapping={
            "study-a": {"interviewers": ["is_study_interviewer"]},
            "Missing Study": {"interviewers": ["viewer"]},
        },
    )
    desired = desired_grant_keys(
        provider_mapping,
        ["medlog-user-manager", "exporters", "interviewers", "unrelated"],
        {"study-a": STUDY_A},
    )
    assert desired == {
        GrantKey(RoleKey.USER_MANAGER, GrantScope.INSTANCE),
        GrantKey(RoleKey.EXPORTER, GrantScope.ALL_STUDIES),
        GrantKey(RoleKey.INTERVIEWER, GrantScope.STUDY, STUDY_A),
    }


def test_bare_role_keys_are_no_implicit_groups():
    assert desired_grant_keys(mapping(), ["admin", "user_manager"], {}) == set()


def test_mapping_references_find_studies_by_key_before_display_name():
    studies = [
        StudyReferenceTarget(STUDY_A, key="alpha", display_name="Beta"),
        StudyReferenceTarget(STUDY_B, key="beta", display_name="Alpha"),
    ]
    matches, by_display_name, unmatched = match_study_references(
        ["alpha", "Alpha", "Gamma"], studies, "IdP One"
    )
    assert matches == {"alpha": STUDY_A, "Alpha": STUDY_B}
    assert by_display_name == ["Alpha"]
    assert unmatched == ["Gamma"]


def test_reference_that_is_one_studys_key_and_another_studys_name_is_logged_as_error(caplog):
    # The migration derives keys from display names, oldest study first: a mapping written
    # by display name for the newer study now also is the key of the older one.
    studies = [
        StudyReferenceTarget(STUDY_A, key="diabetes-study", display_name="Diabetes Study"),
        StudyReferenceTarget(STUDY_B, key="diabetes-study-2", display_name="diabetes-study"),
        StudyReferenceTarget(uuid.uuid4(), key="same-name", display_name="same-name"),
    ]
    caplog.set_level("WARNING")

    matches, by_display_name, _ = match_study_references(
        ["diabetes-study", "same-name"], studies, "Ambiguity IdP"
    )

    assert matches["diabetes-study"] == STUDY_A
    assert by_display_name == []
    [error] = [record for record in caplog.records if record.levelno == logging.ERROR]
    message = error.getMessage()
    assert "Ambiguity IdP" in message and "'diabetes-study'" in message
    assert "Diabetes Study" in message and "diabetes-study-2" in message


@pytest.mark.parametrize(
    "claim, expected, is_warned",
    [
        (None, None, False),
        ("oidc-group-admins", None, True),
        ({"0": "oidc-group-admins"}, None, True),
        (["oidc-group-admins", 5], None, True),
        ([["oidc-group-admins"]], None, True),
        (5, None, True),
        ([], [], False),
        (["first", "second"], ["first", "second"], False),
    ],
    ids=["null", "string", "dict", "mixed-list", "nested-list", "number", "empty", "list"],
)
def test_groups_claim_that_is_no_list_of_strings_counts_as_missing(
    claim, expected, is_warned, caplog
):
    from medlogserver.model.user_info_oidc import groups_from_claim

    caplog.set_level("WARNING")
    assert groups_from_claim(claim, claim_name="groups", provider_slug=PROVIDER) == expected
    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == int(is_warned)
    if is_warned:
        assert PROVIDER in warnings[0] and "'groups'" in warnings[0]
        # The claim content itself (group names) never goes to the log.
        assert "oidc-group-admins" not in warnings[0]


def test_groups_claim_is_also_found_in_the_nested_userinfo():
    from medlogserver.config import Config
    from medlogserver.model.user_info_oidc import UserInfoOidc

    provider = Config.OpenIDConnectProvider(
        PROVIDER_DISPLAY_NAME="IdP One",
        CONFIGURATION_ENDPOINT="http://idp.invalid/.well-known/openid-configuration",
        CLIENT_ID="client",
        CLIENT_SECRET="secret",
    )
    nested = {"sub": "someone", "userinfo": {"email": "someone@test.com", "groups": ["a"]}}
    assert UserInfoOidc.from_raw_userinfo(nested, provider).groups == ["a"]
    absent = {"sub": "someone", "email": "someone@test.com"}
    assert UserInfoOidc.from_raw_userinfo(absent, provider).groups is None


# ── what the sync changes ─────────────────────────────────────────────────────


def test_sync_creates_missing_and_deletes_surplus_grants_of_the_provider_only():
    kept = existing("viewer", "study", STUDY_A)
    surplus = existing("study_admin", "study", STUDY_A)
    desired = {kept.key, GrantKey("exporter", "all_studies")}
    other_sources = [
        existing("study_admin", "study", STUDY_A, source="manual"),
        existing("admin", "instance", source="config"),
        existing("study_admin", "study", STUDY_A, source="oidc:other-idp"),
        existing("viewer", "study", STUDY_B, source="provisioning"),
    ]
    plan = plan_sync(PROVIDER, desired, [kept, surplus, *other_sources])
    assert plan.to_create == [GrantKey("exporter", "all_studies")]
    assert plan.to_delete == [surplus]
    assert plan.to_adopt == []


def test_legacy_grant_still_given_by_the_mapping_is_taken_over_by_the_provider():
    legacy = existing("interviewer", "study", STUDY_A, "legacy", frozenset({PROVIDER}))
    plan = plan_sync(PROVIDER, {legacy.key}, [legacy])
    assert plan.to_adopt == [legacy]
    assert plan.to_create == [] and plan.to_delete == []


def test_legacy_grant_also_held_from_the_provider_is_removed():
    legacy = existing("interviewer", "study", STUDY_A, "legacy", frozenset({PROVIDER}))
    held = existing("interviewer", "study", STUDY_A)
    plan = plan_sync(PROVIDER, {held.key}, [held, legacy])
    assert plan.to_delete == [legacy]
    assert plan.to_adopt == [] and plan.to_create == []


@pytest.mark.parametrize(
    "legacy_providers, is_deleted",
    [
        (frozenset({PROVIDER}), True),
        (None, True),
        (frozenset({PROVIDER, "idp-two"}), False),
        (frozenset({"idp-two"}), False),
        (frozenset(), False),
    ],
    ids=["only-this-provider", "no-record", "two-providers", "other-provider", "no-provider"],
)
def test_legacy_grant_no_longer_given_is_deleted_only_when_no_other_provider_could_give_it(
    legacy_providers, is_deleted
):
    legacy = existing("admin", "instance", None, "legacy", legacy_providers)
    plan = plan_sync(PROVIDER, set(), [legacy])
    assert (plan.to_delete == [legacy]) is is_deleted
    assert plan.to_adopt == [] and plan.to_create == []


def test_legacy_grant_of_another_provider_is_not_taken_over():
    legacy = existing("viewer", "study", STUDY_A, "legacy", frozenset({"idp-two"}))
    plan = plan_sync(PROVIDER, {legacy.key}, [legacy])
    assert plan.to_adopt == []
    assert plan.to_create == [legacy.key]


# ── stored in the database ────────────────────────────────────────────────────


def run_in_session(work):
    from medlogserver.db._session import get_async_session_context

    async def run():
        async with get_async_session_context() as session:
            return await work(session)

    return asyncio.run(run())


def add_user_and_study(name: str):
    from medlogserver.model.study import Study
    from medlogserver.model.user import User

    async def insert(session):
        user = User(user_name=name)
        study = Study(display_name=f"Study of {name}")
        session.add(user)
        session.add(study)
        await session.commit()
        await session.refresh(user)
        await session.refresh(study)
        return user, study

    return run_in_session(insert)


def stored_grants_and_events(user_id):
    from sqlmodel import select

    from medlogserver.model.access_grant import AccessAuditEvent, AccessGrant

    async def query(session):
        grants = (
            await session.exec(select(AccessGrant).where(AccessGrant.user_id == user_id))
        ).all()
        events = (
            await session.exec(
                select(AccessAuditEvent).where(AccessAuditEvent.target_user_id == user_id)
            )
        ).all()
        return list(grants), list(events)

    return run_in_session(query)


def sync(user, groups, provider_mapping, auto_create_studies=False):
    from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
    from medlogserver.db.study import StudyCRUD

    async def work(session):
        return await sync_provider_grants_of_user(
            user,
            groups,
            provider_mapping,
            grant_crud=AccessGrantCRUD(session),
            audit_crud=AccessAuditEventCRUD(session),
            study_crud=StudyCRUD(session),
            auto_create_studies=auto_create_studies,
            trigger="login",
        )

    return run_in_session(work)


def test_sync_stores_grants_and_one_audit_event_per_changed_study(isolated_db):
    user, study = add_user_and_study("synced")
    provider_mapping = mapping(
        role_mapping={"exporters": ["exporter"]},
        study_permission_mapping={study.key: {"leads": ["study_admin"]}},
    )
    sync(user, ["exporters", "leads"], provider_mapping)
    grants, events = stored_grants_and_events(user.id)
    assert {(grant.role, grant.scope, grant.study_id, grant.source) for grant in grants} == {
        ("exporter", "all_studies", None, PROVIDER_SOURCE),
        ("study_admin", "study", study.id, PROVIDER_SOURCE),
    }
    assert {(event.action, event.actor_kind, event.source) for event in events} == {
        ("oidc_sync", "oidc_sync", PROVIDER_SOURCE)
    }
    added_by_study = {event.study_id: event.details["added"] for event in events}
    assert added_by_study == {
        None: [{"role": "exporter", "scope": "all_studies", "study_key": None}],
        study.id: [{"role": "study_admin", "scope": "study", "study_key": study.key}],
    }
    assert {event.details["trigger"] for event in events} == {"login"}

    sync(user, ["exporters"], provider_mapping)
    grants, events = stored_grants_and_events(user.id)
    assert [(grant.role, grant.scope) for grant in grants] == [("exporter", "all_studies")]
    [removal] = [event for event in events if event.details["removed"]]
    assert removal.study_id == study.id
    assert removal.details["added"] == []
    assert removal.details["removed"] == [
        {"role": "study_admin", "scope": "study", "study_key": study.key, "source": PROVIDER_SOURCE}
    ]

    # Same groups again: nothing to write. A missing claim: nothing changes.
    sync(user, ["exporters"], provider_mapping)
    assert sync(user, None, provider_mapping) is None
    assert len(stored_grants_and_events(user.id)[1]) == 3


def stored_study_and_creation_events(study_key):
    from sqlmodel import select

    from medlogserver.model.access_grant import AccessAuditEvent
    from medlogserver.model.study import Study

    async def query(session):
        study = (await session.exec(select(Study).where(Study.key == study_key))).one()
        events = (
            await session.exec(
                select(AccessAuditEvent).where(AccessAuditEvent.action == "study_created")
            )
        ).all()
        return study, list(events)

    return run_in_session(query)


def test_study_created_from_the_mapping_at_login_is_recorded_with_the_provider(isolated_db):
    user, _ = add_user_and_study("first-mapped")
    provider_mapping = mapping(study_permission_mapping={"neue-studie": {"leads": ["study_admin"]}})
    sync(user, ["leads"], provider_mapping, auto_create_studies=True)

    study, [event] = stored_study_and_creation_events("neue-studie")
    assert event.actor_kind == "oidc_sync"
    assert event.actor_user_id is None
    assert event.study_id == study.id
    assert event.details == {
        "provider": PROVIDER,
        "study_key": "neue-studie",
        "no_permissions": study.no_permissions,
    }
    # The next login finds the study: nothing is created or recorded again.
    sync(user, ["leads"], provider_mapping, auto_create_studies=True)
    assert len(stored_study_and_creation_events("neue-studie")[1]) == 1


def test_parallel_syncs_of_the_same_user_store_and_record_each_change_once(isolated_db):
    from medlogserver.db.access_grant import AccessGrantCRUD

    user, _ = add_user_and_study("parallel")
    seen_changes = []

    def record_changes(created_keys, deleted_ids):
        seen_changes.append((created_keys, deleted_ids))
        return []

    def apply(keys_to_create, grant_ids_to_delete):
        return run_in_session(
            lambda session: AccessGrantCRUD(session).apply_oidc_sync(
                user_id=user.id,
                source=PROVIDER_SOURCE,
                keys_to_create=keys_to_create,
                grant_ids_to_delete=grant_ids_to_delete,
                events_for_applied_changes=record_changes,
            )
        )

    # Both requests computed their plan before the first one stored it.
    exporter = GrantKey("exporter", "all_studies")
    apply([exporter], [])
    apply([exporter], [])
    grants, _ = stored_grants_and_events(user.id)
    assert [(grant.role, grant.source) for grant in grants] == [("exporter", PROVIDER_SOURCE)]
    [grant] = grants
    apply([], [grant.id])
    apply([], [grant.id])
    assert stored_grants_and_events(user.id)[0] == []
    # Only the request that really changed something reports it, so the audit log
    # lists each change once.
    assert seen_changes == [
        ({("exporter", "all_studies", None)}, set()),
        (set(), set()),
        (set(), {grant.id}),
        (set(), set()),
    ]


def test_grants_of_a_provider_no_longer_configured_become_legacy_at_startup(isolated_db):
    from medlogserver.db.access_grant import AccessGrantCRUD
    from medlogserver.db.study import StudyCRUD
    from medlogserver.model.access_grant import AccessGrant

    user, study = add_user_and_study("orphaned")

    async def insert(session):
        for role, source in (
            ("viewer", "oidc:removed-idp"),
            ("interviewer", "oidc:removed-idp"),
            ("interviewer", "legacy"),
            ("exporter", "oidc:still-configured"),
        ):
            session.add(
                AccessGrant(
                    user_id=user.id, role=role, scope="study", study_id=study.id, source=source
                )
            )
        await session.commit()

    run_in_session(insert)
    still_configured = translate_provider_mapping(
        provider_name="Still configured",
        provider_slug="still-configured",
        role_mapping={},
        study_permission_mapping={study.key: {"interviewers": ["interviewer"]}},
        admin_role_name="medlog-admin",
        usermanager_role_name="medlog-user-manager",
    )
    changed = run_in_session(
        lambda session: release_grants_of_removed_providers(
            AccessGrantCRUD(session), StudyCRUD(session), [still_configured]
        )
    )
    assert changed == 2
    grants, events = stored_grants_and_events(user.id)
    assert sorted((grant.role, grant.source) for grant in grants) == [
        ("exporter", "oidc:still-configured"),
        ("interviewer", "legacy"),
        ("viewer", "legacy"),
    ]
    assert sorted(event.details["previous_source"] for event in events) == [
        "oidc:removed-idp",
        "oidc:removed-idp",
    ]
    assert {event.action for event in events} == {"grant_source_changed"}
    # Only a configured provider that could give the grant takes it over at the next login.
    providers_by_role = {event.role: event.details["oidc_providers"] for event in events}
    assert providers_by_role == {"viewer": [], "interviewer": ["still-configured"]}
