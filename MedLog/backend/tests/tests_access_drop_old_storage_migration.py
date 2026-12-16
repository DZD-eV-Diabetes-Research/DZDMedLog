"""The migration that drops the old rights storage (`user.roles`, `study_permission`).

Builds on the seed data of `tests_access_migration.py`: every kind of old right, copied into
grants by revision `a9b0c1d2e3f4`. Runs against SQLite always and against a scratch
PostgreSQL database with `--db=postgres`. No live server involved.
"""

import datetime
import uuid

import pytest
import sqlalchemy as sa

from tests_access_migration import (  # noqa: F401  migration_db is a fixture
    ADMIN_ROLE_NAME,
    BOTH_SLUGS,
    MAPPED_STUDY,
    PROVIDER_SLUG,
    REVISION as GRANTS_REVISION,
    REVISION_BEFORE as OLD_STORAGE_REVISION,
    _alembic_config,
    _audit_events,
    _columns,
    _grants,
    _migrate,
    _seed,
    _tables,
    migration_db,
)

pytestmark = pytest.mark.no_live_server

REVISION = "b0c1d2e3f4a5"


def _has_old_storage(engine) -> bool:
    inspector = sa.inspect(engine)
    return inspector.has_table("study_permission") or "roles" in _columns(engine, "user")


def _insert_grant(
    engine, user_id, role, scope, expires_at=None, study_id=None, source="manual"
) -> None:
    tables = _tables(engine)
    with engine.begin() as connection:
        connection.execute(
            sa.insert(tables["access_grant"]).values(
                id=uuid.uuid4(),
                user_id=user_id,
                role=role,
                scope=scope,
                study_id=study_id,
                source=source,
                expires_at=expires_at,
                granted_at=datetime.datetime(2026, 12, 16),
            )
        )


def test_upgrade_drops_the_old_storage_and_keeps_every_grant(migration_db):
    engine = migration_db
    _migrate("upgrade", OLD_STORAGE_REVISION)
    _seed(engine)
    _migrate("upgrade", GRANTS_REVISION)
    grants_before = set(_grants(engine))
    assert _has_old_storage(engine)

    _migrate("upgrade", REVISION)

    assert not _has_old_storage(engine)
    assert set(_grants(engine)) == grants_before


def test_downgrade_restores_the_old_rights_so_upgrading_again_gives_the_same_grants(
    migration_db,
):
    engine = migration_db
    _migrate("upgrade", OLD_STORAGE_REVISION)
    ids = _seed(engine)
    _migrate("upgrade", GRANTS_REVISION)
    grants_before = set(_grants(engine))
    _migrate("upgrade", REVISION)
    # Neither has an old form: they must not turn into rights of the old version.
    _insert_grant(engine, ids["users"]["p-none"], "exporter", "all_studies")
    _insert_grant(
        engine,
        ids["users"]["stale-strings"],
        "admin",
        "instance",
        expires_at=datetime.datetime(2000, 1, 1),
    )

    _migrate("downgrade", GRANTS_REVISION)

    tables = _tables(engine)
    with engine.connect() as connection:
        roles = {
            row.user_name: row.roles
            for row in connection.execute(
                sa.select(tables["user"].c.user_name, tables["user"].c.roles)
            )
        }
    assert roles["local-admin"] == [ADMIN_ROLE_NAME]
    assert roles["stale-strings"] == []

    _migrate("downgrade", OLD_STORAGE_REVISION)
    _migrate("upgrade", GRANTS_REVISION)
    assert set(_grants(engine)) == grants_before


def test_downgrade_round_trip_loses_a_manual_viewer_next_to_a_provider_interviewer(
    migration_db,
):
    """The old storage can not hold a manual viewer next to a provider owned flag."""
    engine = migration_db
    _migrate("upgrade", OLD_STORAGE_REVISION)
    ids = _seed(engine)
    _migrate("upgrade", REVISION)
    user_id = ids["users"]["p-none"]
    study_id = ids["studies"][MAPPED_STUDY]
    _insert_grant(engine, user_id, "viewer", "study", study_id=study_id)
    _insert_grant(
        engine, user_id, "interviewer", "study", study_id=study_id, source=f"oidc:{PROVIDER_SLUG}"
    )

    _migrate("downgrade", OLD_STORAGE_REVISION)
    _migrate("upgrade", GRANTS_REVISION)

    grants_of_user = {
        (role, source)
        for user_name, role, _, _, source in _grants(engine)
        if user_name == "p-none"
    }
    assert grants_of_user == {("interviewer", "legacy")}
    legacy_event = next(
        event
        for event in _audit_events(engine)
        if event.action == "migrated" and event.target_user_id == user_id
    )
    # the mapping still covers the study, so the next login takes the grant over again
    assert legacy_event.details["oidc_providers"] == BOTH_SLUGS


def test_upgrade_skips_what_a_schema_built_from_the_models_never_had(migration_db):
    from alembic import command
    from sqlmodel import SQLModel

    import medlogserver.model.__tables__  # noqa: F401  registers all tables

    engine = migration_db
    SQLModel.metadata.create_all(engine)
    command.stamp(_alembic_config(), GRANTS_REVISION)

    _migrate("upgrade", REVISION)

    assert not _has_old_storage(engine)
