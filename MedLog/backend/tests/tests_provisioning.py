"""Provisioning files (`APP_PROVISIONING_DATA_YAML_FILES`): accounts, studies and grants that are
created at every start if they are missing.

In-process on a throwaway database. See `access_instance.py`.
"""

import uuid
from pathlib import Path

import pytest
import yaml
from access_instance import Instance
from isolated_db import isolated_database, isolated_db  # noqa: F401

from medlogserver.access.provisioning import ProvisioningFileError
from medlogserver.model.access_grant import AuditAction, AuditActorKind
from medlogserver.worker.tasks import provisioning_data_loader
from medlogserver.worker.tasks.provisioning_data_loader import (
    DataProvisioner,
    TaskLoadProvisioningData,
)

pytestmark = pytest.mark.no_live_server

BACKEND_DIR = Path(__file__).parent.parent
DEMO_FILE = BACKEND_DIR / "provisioning_data" / "demo_data" / "single_study_demo_data.yaml"
DEMO_STUDY_ID = uuid.UUID("b6f2c61b-d388-4412-8c9a-461ece251116")
USER_ID = "11111111-2222-4333-8444-555555555555"
STUDY_ID = "66666666-7777-4888-8999-aaaaaaaaaaaa"


@pytest.fixture
def sqlite_database(request, tmp_path, monkeypatch):
    """One SQLite variant: provisioning does not depend on the database."""
    with isolated_database("sqlite_fk_on", request, tmp_path, monkeypatch) as sqlite_database:
        yield sqlite_database


def stored_grants(instance: Instance) -> set:
    from sqlmodel import select

    from medlogserver.model.access_grant import AccessGrant
    from medlogserver.model.user import User

    async def query(session):
        rows = await session.exec(
            select(
                User.user_name,
                AccessGrant.role,
                AccessGrant.scope,
                AccessGrant.study_id,
                AccessGrant.source,
            ).join(User, User.id == AccessGrant.user_id)
        )
        return set(rows.all())

    return instance._run(instance._in_session(query))


def write_file(tmp_path: Path, items: list) -> Path:
    path = tmp_path / f"provisioning-{uuid.uuid4().hex[:8]}.yaml"
    path.write_text(yaml.safe_dump({"items": items}))
    return path


def user_and_study_items(grants: list) -> list:
    return [
        {"medlogserver.model.user.UserCreate": [{"id": USER_ID, "user_name": "provisioned"}]},
        {
            "medlogserver.model.study.StudyCreate": [
                {"id": STUDY_ID, "display_name": "Provisioned"}
            ]
        },
        {"medlogserver.model.access_grant.AccessGrantProvisioning": grants},
    ]


def test_demo_file_gives_its_rights_as_provisioning_grants_once(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    for _ in range(2):
        instance._run(DataProvisioner(DEMO_FILE).run())

    assert stored_grants(instance) == {
        ("user1", "interviewer", "study", DEMO_STUDY_ID, "provisioning"),
        ("userman", "user_manager", "instance", None, "provisioning"),
        ("userman", "interviewer", "study", DEMO_STUDY_ID, "provisioning"),
        ("admin2", "admin", "instance", None, "provisioning"),
    }
    created = [
        event for event in instance.audit_events() if event.action == AuditAction.GRANT_CREATED
    ]
    assert len(created) == 4
    assert {event.actor_kind for event in created} == {AuditActorKind.CONFIG}


def test_a_grant_revoked_in_medlog_comes_back_while_it_is_in_the_file(
    sqlite_database, monkeypatch, tmp_path
):
    instance = Instance(monkeypatch)
    instance.add_user("admin")
    admin_grant = instance.grant("admin", "admin")
    path = write_file(
        tmp_path,
        user_and_study_items(
            [{"user_id": USER_ID, "role": "viewer", "scope": "study", "study_id": STUDY_ID}]
        ),
    )
    instance._run(DataProvisioner(path).run())
    [provisioned_grant] = instance.grant_ids() - {admin_grant}
    assert instance.delete_grant("admin", provisioned_grant).status_code == 204

    instance._run(DataProvisioner(path).run())

    provisioned = ("provisioned", "viewer", "study", uuid.UUID(STUDY_ID), "provisioning")
    assert provisioned in stored_grants(instance)
    actions = [event.action for event in instance.audit_events() if event.source == "provisioning"]
    assert actions == [
        AuditAction.GRANT_CREATED,
        AuditAction.GRANT_REVOKED,
        AuditAction.GRANT_CREATED,
    ]


def test_configured_provisioning_files_are_loaded_at_start(sqlite_database, monkeypatch, tmp_path):
    instance = Instance(monkeypatch)
    path = write_file(
        tmp_path, user_and_study_items([{"user_id": USER_ID, "role": "admin", "scope": "instance"}])
    )
    monkeypatch.setattr(
        provisioning_data_loader.config, "APP_PROVISIONING_DATA_YAML_FILES", [str(path)]
    )

    instance._run(TaskLoadProvisioningData().work())

    assert stored_grants(instance) == {("provisioned", "admin", "instance", None, "provisioning")}


def _creation_events(instance: Instance) -> list:
    creation_actions = {
        AuditAction.USER_CREATED,
        AuditAction.PASSWORD_SET,
        AuditAction.STUDY_CREATED,
    }
    return [event for event in instance.audit_events() if event.action in creation_actions]


def test_provisioned_account_password_and_study_are_recorded_once_in_the_audit_log(
    sqlite_database, monkeypatch, tmp_path
):
    instance = Instance(monkeypatch)
    path = write_file(
        tmp_path,
        [
            {"medlogserver.model.user.UserCreate": [{"id": USER_ID, "user_name": "provisioned"}]},
            {
                "medlogserver.model.user_auth.UserAuthCreate": [
                    {"user_id": USER_ID, "auth_source_type": "basic", "basic_password": "x" * 12}
                ]
            },
            {
                "medlogserver.model.study.StudyCreate": [
                    {"id": STUDY_ID, "display_name": "Provisioned", "no_permissions": True}
                ]
            },
        ],
    )
    for _ in range(2):
        instance._run(DataProvisioner(path).run())

    events = {event.action: event for event in _creation_events(instance)}
    assert len(_creation_events(instance)) == len(events) == 3
    assert {event.actor_kind for event in events.values()} == {AuditActorKind.CONFIG}
    assert {event.actor_user_id for event in events.values()} == {None}
    user_created = events[AuditAction.USER_CREATED]
    assert user_created.target_user_id == uuid.UUID(USER_ID)
    assert user_created.details == {
        "user_name": "provisioned",
        "with_password": False,
        "via": "provisioning",
    }
    password_set = events[AuditAction.PASSWORD_SET]
    assert password_set.target_user_id == uuid.UUID(USER_ID)
    assert password_set.details == {"user_name": "provisioned", "via": "provisioning"}
    study_created = events[AuditAction.STUDY_CREATED]
    assert study_created.study_id == uuid.UUID(STUDY_ID)
    assert study_created.details == {
        "via": "provisioning",
        "study_key": "provisioned",
        "no_permissions": True,
    }


def test_account_and_study_whose_name_is_taken_are_left_alone_without_an_audit_event(
    sqlite_database, monkeypatch, tmp_path
):
    instance = Instance(monkeypatch)
    instance.add_user("provisioned")
    instance.add_study()
    path = write_file(
        tmp_path,
        [
            {"medlogserver.model.user.UserCreate": [{"id": USER_ID, "user_name": "provisioned"}]},
            {
                "medlogserver.model.study.StudyCreate": [
                    {"id": STUDY_ID, "display_name": "Rules study"}
                ]
            },
        ],
    )

    instance._run(DataProvisioner(path).run())

    assert instance.stored_user("provisioned").id != uuid.UUID(USER_ID)
    assert _creation_events(instance) == []


def test_password_login_for_a_missing_account_stops_the_start(
    sqlite_database, monkeypatch, tmp_path
):
    instance = Instance(monkeypatch)
    path = write_file(
        tmp_path,
        [
            {
                "medlogserver.model.user_auth.UserAuthCreate": [
                    {"user_id": USER_ID, "auth_source_type": "basic", "basic_password": "x" * 12}
                ]
            }
        ],
    )
    with pytest.raises(ProvisioningFileError) as refusal:
        instance._run(DataProvisioner(path).run())
    assert "No user" in str(refusal.value)
    assert _creation_events(instance) == []


@pytest.mark.parametrize(
    "items, expected_message",
    [
        pytest.param(
            [
                {
                    "medlogserver.model.user.UserCreate": [
                        {"id": USER_ID, "user_name": "provisioned", "roles": ["medlog-admin"]}
                    ]
                }
            ],
            "roles",
            id="old_roles_field",
        ),
        pytest.param(
            [
                {
                    "medlogserver.model.study_permission.StudyPermisson": [
                        {"user_id": USER_ID, "study_id": STUDY_ID, "is_study_viewer": True}
                    ]
                }
            ],
            "StudyPermisson",
            id="old_study_permission",
        ),
    ],
)
def test_old_rights_entries_stop_the_start_with_the_new_form(
    sqlite_database, monkeypatch, tmp_path, items, expected_message
):
    instance = Instance(monkeypatch)
    path = write_file(tmp_path, items)
    with pytest.raises(ProvisioningFileError) as refusal:
        instance._run(DataProvisioner(path).run())
    message = str(refusal.value)
    assert expected_message in message
    assert "AccessGrantProvisioning" in message
    assert str(path) in message


@pytest.mark.parametrize(
    "grant, expected_message",
    [
        ({"user_id": USER_ID, "role": "superuser", "scope": "instance"}, "Unknown role"),
        ({"user_id": USER_ID, "role": "admin", "scope": "study", "study_id": STUDY_ID}, "scope"),
        ({"user_id": USER_ID, "role": "viewer", "scope": "study"}, "study_id"),
        ({"user_id": str(uuid.uuid4()), "role": "admin", "scope": "instance"}, "No user"),
        (
            {"user_id": USER_ID, "role": "viewer", "scope": "study", "study_id": str(uuid.uuid4())},
            "No study",
        ),
        ({"user_id": USER_ID, "role": "admin", "scope": "instance", "until": "x"}, "until"),
    ],
    ids=[
        "unknown_role",
        "role_outside_its_scopes",
        "study_scope_without_study",
        "unknown_user",
        "unknown_study",
        "unknown_field",
    ],
)
def test_a_grant_that_can_not_be_given_stops_the_start(
    sqlite_database, monkeypatch, tmp_path, grant, expected_message
):
    instance = Instance(monkeypatch)
    path = write_file(tmp_path, user_and_study_items([grant]))
    with pytest.raises(ProvisioningFileError) as refusal:
        instance._run(DataProvisioner(path).run())
    assert expected_message in str(refusal.value)
    assert instance.grant_ids() == set()
