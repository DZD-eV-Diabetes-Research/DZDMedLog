"""The migration that copies the old roles and study permissions into access grants.

Each test builds a database with the real migration chain up to the revision before
the access grants, seeds it with every kind of old right, runs the upgrade and checks
the grants, the audit events and the study keys. Then it downgrades, checks that the
old data is untouched, and upgrades again.

Runs against SQLite always and against a scratch PostgreSQL database with
`--db=postgres`. No live server involved.
"""

import datetime
import json
import os
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

pytestmark = pytest.mark.no_live_server

REVISION_BEFORE = "f8a9b0c1d2e3"
REVISION = "a9b0c1d2e3f4"

ADMIN_ROLE_NAME = "site-admin"  # differs from the default on purpose
USERMANAGER_ROLE_NAME = "medlog-user-manager"  # the default
PROVIDER_NAME = "Test IdP"
PROVIDER_SLUG = "test-idp"
# a second provider that maps the study only for interviewers
SECOND_PROVIDER_NAME = "Zweiter IdP"
SECOND_PROVIDER_SLUG = "zweiter-idp"
BOTH_SLUGS = sorted([PROVIDER_SLUG, SECOND_PROVIDER_SLUG])
MAPPED_STUDY = "Studie Ä"

PROVIDERS = [
    {
        "PROVIDER_DISPLAY_NAME": PROVIDER_NAME,
        "CONFIGURATION_ENDPOINT": "http://idp.invalid/.well-known/openid-configuration",
        "CLIENT_ID": "client",
        "CLIENT_SECRET": "secret",
        "ROLE_MAPPING": {"idp-admins": [ADMIN_ROLE_NAME]},
        "STUDY_PERMISSION_MAPPING": {
            MAPPED_STUDY: {
                "idp-interviewers": ["is_study_interviewer"],
                "idp-study-admins": ["is_study_admin"],
                "idp-viewers": ["is_study_viewer"],
            }
        },
    },
    {
        "PROVIDER_DISPLAY_NAME": SECOND_PROVIDER_NAME,
        "CONFIGURATION_ENDPOINT": "http://idp2.invalid/.well-known/openid-configuration",
        "CLIENT_ID": "client2",
        "CLIENT_SECRET": "secret2",
        "STUDY_PERMISSION_MAPPING": {
            MAPPED_STUDY: {"other-interviewers": ["is_study_interviewer"]}
        },
    },
]


def _alembic_config():
    import alembic.config

    from medlogserver.run_db_migrations import ALEMBIC_INI_PATH

    return alembic.config.Config(str(ALEMBIC_INI_PATH))


def _migrate(direction: str, revision: str):
    from alembic import command

    getattr(command, direction)(_alembic_config(), revision)


@pytest.fixture(params=["sqlite", "postgres"])
def migration_db(request, tmp_path, monkeypatch):
    """A sync engine on an empty database; SQL_DATABASE_URL points alembic at it."""
    if request.param == "postgres":
        if request.config.getoption("--db") != "postgres":
            pytest.skip("scratch PostgreSQL database needs --db=postgres")
        request.getfixturevalue("database")  # the PostgreSQL test container
        from isolated_db import _drop_pg_database, _pg_maintenance_engine

        session_url = os.environ["SQL_DATABASE_URL"]
        maintenance = _pg_maintenance_engine(session_url)
        name = f"medlog_iso_migration_{uuid.uuid4().hex[:8]}"
        with maintenance.connect() as connection:
            connection.execute(sa.text(f'CREATE DATABASE "{name}"'))
        url = make_url(session_url).set(database=name)
        async_url = url.render_as_string(hide_password=False)
        engine = sa.create_engine(url, poolclass=NullPool)
        cleanup = lambda: (_drop_pg_database(maintenance, name), maintenance.dispose())
    else:
        db_file = tmp_path / "access_migration.sqlite"
        async_url = f"sqlite+aiosqlite:///{db_file}"
        engine = sa.create_engine(f"sqlite:///{db_file}", poolclass=NullPool)
        cleanup = lambda: None

    monkeypatch.setenv("SQL_DATABASE_URL", async_url)
    monkeypatch.setenv("ADMIN_ROLE_NAME", ADMIN_ROLE_NAME)
    monkeypatch.setenv("USERMANAGER_ROLE_NAME", USERMANAGER_ROLE_NAME)
    monkeypatch.setenv("AUTH_OIDC_TOKEN_STORAGE_SECRET", "migration-test-secret")
    monkeypatch.setenv("AUTH_OIDC_PROVIDERS", json.dumps(PROVIDERS))
    try:
        yield engine
    finally:
        engine.dispose()
        cleanup()


#####
# seed data
#####


def _tables(engine):
    """Reflected tables with the uuid columns typed like the models (SQLite stores hex)."""
    metadata = sa.MetaData()
    uuid_columns = {
        "user": ["id"],
        "study": ["id"],
        "study_permission": ["id", "user_id", "study_id"],
        "user_auth": ["id", "user_id", "api_token_source_user_auth_id"],
        "access_grant": ["id", "user_id", "study_id", "granted_by_user_id"],
        "access_audit_event": ["id", "actor_user_id", "target_user_id", "study_id"],
    }
    inspector = sa.inspect(engine)
    tables = {}
    for name, columns in uuid_columns.items():
        if not inspector.has_table(name):
            continue
        tables[name] = sa.Table(
            name,
            metadata,
            *[sa.Column(column, sa.Uuid(), primary_key=column == "id") for column in columns],
            autoload_with=engine,
        )
    return tables


# creation time of the seeded rows; studies follow one minute apart, in creation order
SEEDED_AT = datetime.datetime(2026, 1, 1, 12, 0, 0)

# (user_name, roles, last_oidc_login_at set, login records in user_auth)
USERS = [
    ("local-admin", [ADMIN_ROLE_NAME], False, ["basic"]),
    ("oidc-admin", [ADMIN_ROLE_NAME, USERMANAGER_ROLE_NAME], True, []),
    ("stale-strings", ["medlog-admin", "admin", "usermanager", "something"], False, ["basic"]),
    ("local-usermanager", [USERMANAGER_ROLE_NAME], False, ["basic"]),
    # OIDC accounts that did not log in since last_oidc_login_at exists
    ("oidc-dormant", [ADMIN_ROLE_NAME], False, []),
    ("oidc-with-record", [USERMANAGER_ROLE_NAME], False, ["basic", "oidc"]),
]

# studies in creation order: (display name, no_permissions, deactivated)
STUDIES = [
    (MAPPED_STUDY, False, False),
    ("Studie-Ä!", False, False),  # same slug as the first one
    ("Offene Studie", True, False),
    ("Alte Studie", False, True),
    ("   ", False, False),  # a name without any letter
]

VIEWER_FLAG, INTERVIEWER_FLAG, ADMIN_FLAG = (
    "is_study_viewer",
    "is_study_interviewer",
    "is_study_admin",
)

# (user_name, study display name, set flags, OIDC owned flags) -> expected grants
PERMISSIONS = [
    # manual rows: highest flag wins
    ("p-none", MAPPED_STUDY, [], [], []),
    ("p-v", MAPPED_STUDY, [VIEWER_FLAG], [], [("viewer", "manual")]),
    ("p-i", MAPPED_STUDY, [INTERVIEWER_FLAG], [], [("interviewer", "manual")]),
    ("p-vi", MAPPED_STUDY, [VIEWER_FLAG, INTERVIEWER_FLAG], [], [("interviewer", "manual")]),
    ("p-a", MAPPED_STUDY, [ADMIN_FLAG], [], [("study_admin", "manual")]),
    ("p-va", MAPPED_STUDY, [VIEWER_FLAG, ADMIN_FLAG], [], [("study_admin", "manual")]),
    ("p-ia", MAPPED_STUDY, [INTERVIEWER_FLAG, ADMIN_FLAG], [], [("study_admin", "manual")]),
    (
        "p-via",
        MAPPED_STUDY,
        [VIEWER_FLAG, INTERVIEWER_FLAG, ADMIN_FLAG],
        [],
        [("study_admin", "manual")],
    ),
    # OIDC owned flags
    (
        "o-stale-viewer",
        MAPPED_STUDY,
        [VIEWER_FLAG, INTERVIEWER_FLAG],
        [INTERVIEWER_FLAG],
        [("interviewer", "legacy")],
    ),
    (
        "o-mixed",
        MAPPED_STUDY,
        [VIEWER_FLAG, INTERVIEWER_FLAG, ADMIN_FLAG],
        [INTERVIEWER_FLAG],
        [("interviewer", "legacy"), ("study_admin", "manual")],
    ),
    (
        "o-both-owned",
        MAPPED_STUDY,
        [INTERVIEWER_FLAG, ADMIN_FLAG],
        [ADMIN_FLAG, INTERVIEWER_FLAG],
        [("study_admin", "legacy")],
    ),
    ("o-viewer", MAPPED_STUDY, [VIEWER_FLAG], [VIEWER_FLAG], [("viewer", "legacy")]),
    ("o-owned-but-unset", MAPPED_STUDY, [VIEWER_FLAG], [INTERVIEWER_FLAG], [("viewer", "manual")]),
    (
        "o-low-owned",
        MAPPED_STUDY,
        [VIEWER_FLAG, INTERVIEWER_FLAG],
        [VIEWER_FLAG],
        [("viewer", "legacy"), ("interviewer", "manual")],
    ),
    # other studies
    ("p-open", "Offene Studie", [VIEWER_FLAG], [], [("viewer", "manual")]),
    ("p-old", "Alte Studie", [VIEWER_FLAG, INTERVIEWER_FLAG], [], [("interviewer", "manual")]),
    (
        "o-unmapped-study",
        "Studie-Ä!",
        [INTERVIEWER_FLAG],
        [INTERVIEWER_FLAG],
        [("interviewer", "legacy")],
    ),
]

EXPECTED_KEYS = {
    MAPPED_STUDY: "studie-ae",
    "Studie-Ä!": "studie-ae-2",
    "Offene Studie": "offene-studie",
    "Alte Studie": "alte-studie",
    "   ": "study",
}


def _seed(engine) -> dict:
    tables = _tables(engine)
    user_ids = {}
    study_ids = {}
    with engine.begin() as connection:
        all_users = USERS + [(permission[0], None, False, ["basic"]) for permission in PERMISSIONS]
        for number, (user_name, roles, oidc, logins) in enumerate(all_users):
            user_ids[user_name] = uuid.uuid4()
            connection.execute(
                sa.insert(tables["user"]).values(
                    id=user_ids[user_name],
                    user_name=user_name,
                    roles=roles,
                    created_at=SEEDED_AT,
                    deactivated=False,
                    is_email_verified=False,
                    last_oidc_login_at=SEEDED_AT if oidc else None,
                )
            )
            for login in logins:
                connection.execute(
                    sa.insert(tables["user_auth"]).values(
                        id=uuid.uuid4(),
                        user_id=user_ids[user_name],
                        created_at=SEEDED_AT,
                        auth_source_type=login,
                        salt=b"salt",
                    )
                )
        for number, (name, no_permissions, deactivated) in enumerate(STUDIES):
            study_ids[name] = uuid.uuid4()
            connection.execute(
                sa.insert(tables["study"]).values(
                    id=study_ids[name],
                    display_name=name,
                    no_permissions=no_permissions,
                    deactivated=deactivated,
                    created_at=SEEDED_AT + datetime.timedelta(minutes=number),
                    proband_external_id_normalization="NONE",
                )
            )
        for user_name, study_name, flags, owned, _ in PERMISSIONS:
            connection.execute(
                sa.insert(tables["study_permission"]).values(
                    id=uuid.uuid4(),
                    user_id=user_ids[user_name],
                    study_id=study_ids[study_name],
                    is_study_viewer=VIEWER_FLAG in flags,
                    is_study_interviewer=INTERVIEWER_FLAG in flags,
                    is_study_admin=ADMIN_FLAG in flags,
                    oidc_managed_permissions=owned,
                )
            )
    return {"users": user_ids, "studies": study_ids}


def _expected_grants(with_providers=True):
    oidc = "legacy" if with_providers else "manual"
    expected = {
        ("local-admin", "admin", "instance", None, "manual"),
        ("oidc-admin", "admin", "instance", None, oidc),
        ("oidc-admin", "user_manager", "instance", None, oidc),
        ("local-usermanager", "user_manager", "instance", None, "manual"),
        ("oidc-dormant", "admin", "instance", None, oidc),
        ("oidc-with-record", "user_manager", "instance", None, oidc),
    }
    for user_name, study_name, _, _, grants in PERMISSIONS:
        for role, source in grants:
            expected.add((user_name, role, "study", EXPECTED_KEYS[study_name], source))
    return expected


def _grants(engine) -> dict:
    tables = _tables(engine)
    with engine.connect() as connection:
        users = {row.id: row.user_name for row in connection.execute(sa.select(tables["user"]))}
        keys = {row.id: row.key for row in connection.execute(sa.select(tables["study"]))}
        rows = connection.execute(sa.select(tables["access_grant"])).all()
    return {
        (
            users[row.user_id],
            row.role,
            row.scope,
            keys[row.study_id] if row.study_id else None,
            row.source,
        ): row
        for row in rows
    }


def _audit_events(engine) -> list:
    tables = _tables(engine)
    with engine.connect() as connection:
        return connection.execute(sa.select(tables["access_audit_event"])).all()


def _legacy_snapshot(engine) -> dict:
    tables = _tables(engine)
    with engine.connect() as connection:
        roles = {
            row.user_name: row.roles
            for row in connection.execute(
                sa.select(tables["user"].c.user_name, tables["user"].c.roles)
            )
        }
        permissions = sorted(
            (
                str(row.user_id),
                str(row.study_id),
                row.is_study_viewer,
                row.is_study_interviewer,
                row.is_study_admin,
                tuple(row.oidc_managed_permissions or []),
            )
            for row in connection.execute(sa.select(tables["study_permission"]))
        )
    return {"roles": roles, "permissions": permissions}


def _columns(engine, table) -> dict:
    return {column["name"]: column for column in sa.inspect(engine).get_columns(table)}


#####
# tests
#####


def test_migration_copies_roles_and_study_permissions_into_grants(migration_db):
    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    before = _legacy_snapshot(engine)

    _migrate("upgrade", REVISION)

    grants = _grants(engine)
    assert set(grants) == _expected_grants()
    for grant in grants.values():
        assert grant.expires_at is None
        assert grant.granted_by_user_id is None

    # the old data is left exactly as it was
    assert _legacy_snapshot(engine) == before

    # study keys: slug, umlauts transliterated, duplicates get a suffix
    with engine.connect() as connection:
        keys = {
            row.display_name: row.key
            for row in connection.execute(sa.text("SELECT display_name, key FROM study"))
        }
    assert keys == EXPECTED_KEYS
    assert _columns(engine, "study")["key"]["nullable"] is False
    study_key_indexes = [
        index
        for index in sa.inspect(engine).get_indexes("study")
        if index["column_names"] == ["key"]
    ]
    assert len(study_key_indexes) == 1 and study_key_indexes[0]["unique"]
    assert _columns(engine, "user")["expected_auth_source"]["nullable"] is True


def test_migration_writes_one_audit_event_per_grant_and_per_dropped_role(
    migration_db,
):
    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    _migrate("upgrade", REVISION)

    grants = _grants(engine)
    events = _audit_events(engine)
    migrated = [event for event in events if event.action == "migrated"]
    dropped = [event for event in events if event.action == "migration_dropped"]

    assert len(migrated) == len(grants)
    assert {event.actor_kind for event in events} == {"migration"}
    assert all(event.actor_user_id is None for event in events)
    by_target = {
        (event.target_user_id, event.role, event.study_id, event.source): event
        for event in migrated
    }
    for grant in grants.values():
        event = by_target[(grant.user_id, grant.role, grant.study_id, grant.source)]
        assert event.scope == grant.scope

    # role strings that gave no rights (old default, demo strings, unknown) are dropped
    stale_user = ids["users"]["stale-strings"]
    assert all("migration_config" in event.details for event in dropped)
    assert sorted(event.details["value"] for event in dropped) == sorted(
        ["medlog-admin", "admin", "usermanager", "something"]
    )
    assert {event.target_user_id for event in dropped} == {stale_user}

    # details: names copied, origin and covering providers recorded
    def event_for(user_name, role, source):
        user_id = ids["users"][user_name]
        return next(
            event
            for event in migrated
            if event.target_user_id == user_id and event.role == role and event.source == source
        )

    admin_event = event_for("oidc-admin", "admin", "legacy")
    assert admin_event.details["user_name"] == "oidc-admin"
    assert admin_event.details["from"] == [f"user.roles: {ADMIN_ROLE_NAME}"]
    # the implicit group named like the role applies on every provider
    assert admin_event.details["oidc_providers"] == BOTH_SLUGS
    assert admin_event.details["oidc_evidence"] == "last_oidc_login_at"
    assert admin_event.details["migration_config"] == {
        "admin_role_name": ADMIN_ROLE_NAME,
        "usermanager_role_name": USERMANAGER_ROLE_NAME,
        "oidc_providers": BOTH_SLUGS,
    }
    assert (
        event_for("oidc-dormant", "admin", "legacy").details["oidc_evidence"] == "no_local_password"
    )
    assert (
        event_for("oidc-with-record", "user_manager", "legacy").details["oidc_evidence"]
        == "oidc_login_record"
    )
    assert "oidc_evidence" not in event_for("local-admin", "admin", "manual").details

    mixed_legacy = event_for("o-mixed", "interviewer", "legacy")
    assert mixed_legacy.details["study_key"] == "studie-ae"
    assert mixed_legacy.details["from"] == ["study_permission: is_study_interviewer"]
    # both providers map the study for interviewers
    assert mixed_legacy.details["oidc_providers"] == BOTH_SLUGS
    # only the first one maps it for study admins and viewers
    assert event_for("o-both-owned", "study_admin", "legacy").details["oidc_providers"] == [
        PROVIDER_SLUG
    ]
    assert event_for("o-low-owned", "viewer", "legacy").details["oidc_providers"] == [PROVIDER_SLUG]
    assert "oidc_providers" not in event_for("o-mixed", "study_admin", "manual").details

    # no provider maps the renamed study any more: nobody may reconcile it
    unmapped = event_for("o-unmapped-study", "interviewer", "legacy")
    assert unmapped.details["oidc_providers"] == []


def test_migrated_grants_resolve_to_the_old_rights(migration_db):
    from medlogserver.access.capabilities import Capability
    from medlogserver.access.resolver import GrantInput, StudyState, resolve

    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    _migrate("upgrade", REVISION)

    grants = _grants(engine)
    studies = [
        StudyState(id=ids["studies"][name], no_permissions=is_open, deactivated=is_deactivated)
        for name, is_open, is_deactivated in STUDIES
    ]
    mapped = ids["studies"][MAPPED_STUDY]

    def access_of(user_name):
        user_id = ids["users"][user_name]
        return resolve(
            user_active=True,
            grants=[
                GrantInput(
                    grant_id=grant.id,
                    role=grant.role,
                    scope=grant.scope,
                    study_id=grant.study_id,
                    source=grant.source,
                    expires_at=grant.expires_at,
                )
                for grant in grants.values()
                if grant.user_id == user_id
            ],
            studies=studies,
            now=datetime.datetime(2026, 12, 14),
        )

    assert access_of("local-admin").has_global(Capability.SYSTEM_MANAGE)
    assert access_of("local-usermanager").has_global(Capability.USER_MANAGE)
    assert not access_of("stale-strings").has_global(Capability.USER_READ)
    # stale viewer next to an OIDC owned interviewer: still interviewer
    assert access_of("o-stale-viewer").study(mapped).has(Capability.DATA_WRITE)
    # manual study admin next to an OIDC owned interviewer
    assert access_of("o-mixed").study(mapped).has(Capability.DATA_MANAGE)
    # a viewer reads but does not write
    viewer = access_of("p-v").study(mapped)
    assert viewer.has(Capability.DATA_READ) and not viewer.has(Capability.DATA_WRITE)
    # a row without flags gave nothing and gives nothing
    assert not access_of("p-none").has_study(Capability.STUDY_VIEW, mapped)


def test_migration_downgrade_keeps_old_rights_and_upgrades_again(migration_db):
    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    _seed(engine)
    before = _legacy_snapshot(engine)
    _migrate("upgrade", REVISION)
    first = set(_grants(engine))

    _migrate("downgrade", REVISION_BEFORE)

    inspector = sa.inspect(engine)
    assert not inspector.has_table("access_grant")
    assert not inspector.has_table("access_audit_event")
    assert "key" not in _columns(engine, "study")
    assert "expected_auth_source" not in _columns(engine, "user")
    assert _legacy_snapshot(engine) == before

    _migrate("upgrade", REVISION)
    assert set(_grants(engine)) == first


def test_migration_skips_what_a_schema_built_from_the_models_already_has(
    migration_db,
):
    """A database created by create_all already has every new table and column."""
    from sqlmodel import SQLModel

    import medlogserver.model.__tables__  # noqa: F401  registers all tables

    engine = migration_db
    SQLModel.metadata.create_all(engine)
    from alembic import command

    command.stamp(_alembic_config(), REVISION_BEFORE)

    _migrate("upgrade", REVISION)

    assert sa.inspect(engine).has_table("access_grant")
    assert _grants(engine) == {}


def test_migration_skips_study_permissions_of_missing_users_or_studies(
    migration_db,
):
    engine = migration_db
    if engine.dialect.name != "sqlite":
        pytest.skip("only SQLite (foreign keys off) can hold such rows")
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    tables = _tables(engine)
    with engine.begin() as connection:
        connection.execute(
            sa.insert(tables["study_permission"]).values(
                id=uuid.uuid4(),
                user_id=ids["users"]["p-v"],
                study_id=uuid.uuid4(),  # no such study
                is_study_viewer=True,
                is_study_interviewer=False,
                is_study_admin=True,
                oidc_managed_permissions=[],
            )
        )

    _migrate("upgrade", REVISION)

    assert set(_grants(engine)) == _expected_grants()


def test_migration_without_oidc_provider_makes_user_roles_manual(migration_db, monkeypatch):
    """Nobody overwrites the roles any more, so they are no longer OIDC owned."""
    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    _seed(engine)
    monkeypatch.setenv("AUTH_OIDC_PROVIDERS", "[]")

    _migrate("upgrade", REVISION)

    grants = _grants(engine)
    assert set(grants) == _expected_grants(with_providers=False)
    # flags recorded as OIDC owned stay legacy, with no provider to reconcile them
    events = {
        (event.target_user_id, event.role, event.source): event
        for event in _audit_events(engine)
        if event.action == "migrated"
    }
    legacy_study = grants[("o-stale-viewer", "interviewer", "study", "studie-ae", "legacy")]
    event = events[(legacy_study.user_id, "interviewer", "legacy")]
    assert event.details["oidc_providers"] == []


def _provider(name: str, study_permission_mapping: dict) -> dict:
    return {
        "PROVIDER_DISPLAY_NAME": name,
        "CONFIGURATION_ENDPOINT": "http://idp.invalid/.well-known/openid-configuration",
        "CLIENT_ID": "client",
        "CLIENT_SECRET": "secret",
        "STUDY_PERMISSION_MAPPING": study_permission_mapping,
    }


def test_migration_lets_providers_with_a_new_form_study_mapping_reconcile_legacy_grants(
    migration_db, monkeypatch
):
    """Operators may already write the study key and role keys before the first start."""
    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    monkeypatch.setenv(
        "AUTH_OIDC_PROVIDERS",
        json.dumps(
            [
                _provider("Key Interviewer", {"studie-ae": {"group": ["interviewer"]}}),
                _provider("Name Study Admin", {MAPPED_STUDY: {"group": ["study_admin"]}}),
                _provider("Name Viewer", {MAPPED_STUDY: {"group": ["viewer"]}}),
                _provider("Other Study", {"studie-ae-2": {"group": ["study_admin"]}}),
            ]
        ),
    )

    _migrate("upgrade", REVISION)

    migrated = [event for event in _audit_events(engine) if event.action == "migrated"]

    def providers_of_legacy_grant(user_name, role):
        user_id = ids["users"][user_name]
        return next(
            event.details["oidc_providers"]
            for event in migrated
            if event.target_user_id == user_id and event.role == role and event.source == "legacy"
        )

    # a provider of exactly the role wins over the providers of higher roles
    assert providers_of_legacy_grant("o-viewer", "viewer") == ["name-viewer"]
    assert providers_of_legacy_grant("o-stale-viewer", "interviewer") == ["key-interviewer"]
    assert providers_of_legacy_grant("o-both-owned", "study_admin") == ["name-study-admin"]
    # the key of the second study does not cover the first one, and the other way round;
    # with nobody giving interviewer there, the provider of study_admin is listed
    assert providers_of_legacy_grant("o-unmapped-study", "interviewer") == ["other-study"]


def _migrated_providers_of_legacy_grant(engine, user_id, role) -> list:
    return next(
        event.details["oidc_providers"]
        for event in _audit_events(engine)
        if event.action == "migrated"
        and event.target_user_id == user_id
        and event.role == role
        and event.source == "legacy"
    )


def test_provider_that_gave_a_legacy_study_role_can_remove_it_while_another_gives_a_higher_role(
    migration_db, monkeypatch
):
    """A provider that gives a higher role on the same study must not be recorded for the
    legacy grant: the sync removes a legacy grant only when its provider is the only one
    recorded, so the extra entry would keep the grant forever."""
    from medlogserver.access.oidc_sync import ExistingGrant, GrantKey, plan_sync

    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    monkeypatch.setenv(
        "AUTH_OIDC_PROVIDERS",
        json.dumps(
            [
                _provider("Interviewer IdP", {MAPPED_STUDY: {"interviewers": [INTERVIEWER_FLAG]}}),
                _provider("Study Admin IdP", {MAPPED_STUDY: {"admins": ["study_admin"]}}),
            ]
        ),
    )

    _migrate("upgrade", REVISION)

    user_id = ids["users"]["o-stale-viewer"]
    recorded_providers = _migrated_providers_of_legacy_grant(engine, user_id, "interviewer")
    assert recorded_providers == ["interviewer-idp"]

    # The user left the interviewer group: the sync of that provider removes the grant, the
    # sync of the provider of the higher role leaves it alone.
    legacy_interviewer = ExistingGrant(
        grant_id=uuid.uuid4(),
        key=GrantKey(role="interviewer", scope="study", study_id=ids["studies"][MAPPED_STUDY]),
        source="legacy",
        legacy_providers=frozenset(recorded_providers),
    )
    assert plan_sync("interviewer-idp", set(), [legacy_interviewer]).to_delete == [
        legacy_interviewer
    ]
    assert plan_sync("study-admin-idp", set(), [legacy_interviewer]).to_delete == []


def test_migration_reads_old_flags_of_one_group_as_the_role_of_the_highest_flag(
    migration_db, monkeypatch
):
    """The sync at login gives such a group only the highest role. The legacy grant of that
    role is attributed to the provider as an exact match, the legacy grant of a lower flag
    through the fallback to a higher role, so the provider can remove both."""
    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    monkeypatch.setenv(
        "AUTH_OIDC_PROVIDERS",
        json.dumps(
            [
                _provider(
                    "Old Flags IdP", {MAPPED_STUDY: {"group": [VIEWER_FLAG, INTERVIEWER_FLAG]}}
                )
            ]
        ),
    )

    _migrate("upgrade", REVISION)

    stale_viewer = ids["users"]["o-stale-viewer"]
    viewer = ids["users"]["o-viewer"]
    assert _migrated_providers_of_legacy_grant(engine, stale_viewer, "interviewer") == [
        "old-flags-idp"
    ]
    assert _migrated_providers_of_legacy_grant(engine, viewer, "viewer") == ["old-flags-idp"]


def test_single_provider_giving_only_a_higher_study_role_can_remove_the_legacy_grant(
    migration_db, monkeypatch
):
    """The operator rewrote an interviewer flag mapping to study_admin before the first start.
    Without that provider listed, nobody could ever remove the legacy interviewer grant, and
    the user would keep writing data after leaving the IdP group."""
    from medlogserver.access.oidc_sync import ExistingGrant, GrantKey, plan_sync

    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    monkeypatch.setenv(
        "AUTH_OIDC_PROVIDERS",
        json.dumps([_provider("Study Admin IdP", {"studie-ae": {"team": ["study_admin"]}})]),
    )

    _migrate("upgrade", REVISION)

    user_id = ids["users"]["o-stale-viewer"]
    recorded_providers = _migrated_providers_of_legacy_grant(engine, user_id, "interviewer")
    assert recorded_providers == ["study-admin-idp"]
    assert _migrated_providers_of_legacy_grant(engine, ids["users"]["o-viewer"], "viewer") == [
        "study-admin-idp"
    ]

    legacy_interviewer = ExistingGrant(
        grant_id=uuid.uuid4(),
        key=GrantKey(role="interviewer", scope="study", study_id=ids["studies"][MAPPED_STUDY]),
        source="legacy",
        legacy_providers=frozenset(recorded_providers),
    )
    assert plan_sync("study-admin-idp", set(), [legacy_interviewer]).to_delete == [
        legacy_interviewer
    ]


def test_migration_does_not_attribute_a_legacy_viewer_grant_to_a_provider_of_exporter(
    migration_db, monkeypatch
):
    """No old flag became exporter, so an export group is no rewrite of the viewer mapping;
    its sync must not take the viewer right of everybody outside that group."""
    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    monkeypatch.setenv(
        "AUTH_OIDC_PROVIDERS",
        json.dumps([_provider("Export IdP", {"studie-ae": {"export": ["exporter"]}})]),
    )

    _migrate("upgrade", REVISION)

    assert _migrated_providers_of_legacy_grant(engine, ids["users"]["o-viewer"], "viewer") == []


def test_migrated_schema_enforces_grant_uniqueness_and_scope(migration_db):
    engine = migration_db
    _migrate("upgrade", REVISION_BEFORE)
    ids = _seed(engine)
    _migrate("upgrade", REVISION)
    tables = _tables(engine)
    user = ids["users"]["p-none"]
    study = ids["studies"][MAPPED_STUDY]

    def insert(**values):
        row = {
            "id": uuid.uuid4(),
            "user_id": user,
            "role": "viewer",
            "scope": "study",
            "study_id": study,
            "source": "manual",
            "granted_at": SEEDED_AT,
        }
        row.update(values)
        with engine.begin() as connection:
            connection.execute(sa.insert(tables["access_grant"]).values(**row))

    insert()
    insert(source="oidc:test-idp")  # same role from another source
    insert(role="admin", scope="instance", study_id=None)
    for duplicate in (
        {},  # same study grant again
        {"role": "admin", "scope": "instance", "study_id": None},
    ):
        with pytest.raises(sa.exc.IntegrityError):
            insert(**duplicate)
    for mismatch in (
        {"scope": "study", "study_id": None},
        {"scope": "instance"},  # instance grant with a study
        {"scope": "everything", "study_id": None},
    ):
        with pytest.raises(sa.exc.IntegrityError):
            insert(role="exporter", **mismatch)
