"""The command line access tools (break-glass grant, list, report) and the grant expiry job.

They work on the database directly, so they run in-process on a throwaway database. See
`access_instance.py`.
"""

import datetime
import io
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from access_instance import Instance, utc_now
from isolated_db import isolated_database, isolated_db  # noqa: F401
from medlogserver.access import cli
from medlogserver.access.capabilities import Capability
from medlogserver.access.mode import AccessManagementMode
from medlogserver.model.access_grant import AuditAction, AuditActorKind

pytestmark = pytest.mark.no_live_server

BACKEND_DIR = Path(__file__).parent.parent


@pytest.fixture
def sqlite_database(request, tmp_path, monkeypatch):
    """One SQLite variant: these commands do not depend on the database."""
    with isolated_database("sqlite_fk_on", request, tmp_path, monkeypatch) as sqlite_database:
        yield sqlite_database


def run_access_command(*arguments):
    output, errors = io.StringIO(), io.StringIO()
    exit_code = cli.run_cli(["access", *arguments], output=output, errors=errors)
    return exit_code, output.getvalue(), errors.getvalue()


def grant_arguments(user_name, role="admin", *extra):
    return ["grant", "--user", user_name, "--role", role, "--reason", "Zugang verloren", *extra]


def in_days(days: float) -> str:
    return (utc_now() + datetime.timedelta(days=days)).isoformat()


def grants_of(instance: Instance, name: str) -> list:
    from medlogserver.model.access_grant import AccessGrant
    from sqlmodel import select

    async def query(session):
        statement = select(AccessGrant).where(AccessGrant.user_id == instance.users[name].id)
        return list((await session.exec(statement)).all())

    return instance._run(instance._in_session(query))


def access_of(instance: Instance, name: str):
    from medlogserver.access.context import load_access_context
    from medlogserver.db.access_grant import AccessGrantCRUD
    from medlogserver.db.study import StudyCRUD

    user = instance.stored_user(name)

    async def load(session):
        context = await load_access_context(AccessGrantCRUD(session), StudyCRUD(session), user)
        return context.access

    return instance._run(instance._in_session(load))


def events_with_action(instance: Instance, action: str) -> list:
    return [event for event in instance.audit_events() if event.action == action]


# ── access grant ──────────────────────────────────────────────────────────────


def test_cli_grant_gives_the_role_and_writes_a_cli_audit_event(isolated_db, monkeypatch):
    instance = Instance(monkeypatch, AccessManagementMode.MIXED)
    instance.add_user("rescued")

    exit_code, output, errors = run_access_command(*grant_arguments("rescued"))

    assert exit_code == 0, errors
    assert "Granted admin to 'rescued'" in output
    [grant] = grants_of(instance, "rescued")
    assert (grant.role, grant.scope, grant.source) == ("admin", "instance", "manual")
    assert grant.granted_by_user_id is None and grant.expires_at is None
    [event] = events_with_action(instance, AuditAction.GRANT_CREATED)
    assert event.actor_kind == AuditActorKind.CLI and event.actor_user_id is None
    assert event.target_user_id == grant.user_id and event.reason == "Zugang verloren"
    assert event.details["grant_id"] == str(grant.id)
    assert "break_glass" not in event.details
    assert access_of(instance, "rescued").has_global(Capability.ACCESS_GRANT_GLOBAL)


@pytest.mark.parametrize("expires_in_days", [None, 7.5, -1])
def test_cli_grant_in_idp_mode_needs_an_end_within_seven_days(
    sqlite_database, monkeypatch, expires_in_days
):
    instance = Instance(monkeypatch, AccessManagementMode.IDP)
    instance.add_user("rescued")
    extra = [] if expires_in_days is None else ["--expires", in_days(expires_in_days)]

    exit_code, output, errors = run_access_command(*grant_arguments("rescued", "admin", *extra))

    assert exit_code == 1
    assert "--expires" in errors
    assert grants_of(instance, "rescued") == []
    assert instance.audit_events() == []


def test_cli_grant_in_idp_mode_is_marked_as_break_glass(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch, AccessManagementMode.IDP)
    instance.add_user("rescued")

    exit_code, output, errors = run_access_command(
        *grant_arguments("rescued", "admin", "--expires", in_days(2))
    )

    assert exit_code == 0, errors
    [grant] = grants_of(instance, "rescued")
    assert grant.expires_at is not None
    [event] = events_with_action(instance, AuditAction.GRANT_CREATED)
    assert event.details["break_glass"] is True


@pytest.mark.parametrize("expires_in_days, is_allowed", [(1.9, True), (2.1, False)])
def test_cli_grant_in_idp_mode_follows_the_configured_break_glass_days(
    sqlite_database, monkeypatch, expires_in_days, is_allowed
):
    monkeypatch.setenv("ACCESS_BREAK_GLASS_MAX_DAYS", "2")
    instance = Instance(monkeypatch, AccessManagementMode.IDP)
    instance.add_user("rescued")

    exit_code, output, errors = run_access_command(
        *grant_arguments("rescued", "admin", "--expires", in_days(expires_in_days))
    )

    if is_allowed:
        assert exit_code == 0, errors
    else:
        assert exit_code == 1
        assert "at most 2 days" in errors
        assert grants_of(instance, "rescued") == []


def test_cli_grant_of_a_role_already_held_changes_nothing(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("holder")
    grant_id = instance.grant("holder", "user_manager")

    exit_code, output, errors = run_access_command(*grant_arguments("holder", "user_manager"))

    assert exit_code == 0, errors
    assert "already holds" in output
    assert [grant.id for grant in grants_of(instance, "holder")] == [grant_id]
    assert instance.audit_events() == []


def test_cli_grant_replaces_an_expired_grant_of_the_same_role(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("holder")
    expired_id = instance.grant(
        "holder", "user_manager", expires_at=utc_now() - datetime.timedelta(hours=1)
    )

    exit_code, output, errors = run_access_command(*grant_arguments("holder", "user_manager"))

    assert exit_code == 0, errors
    [grant] = grants_of(instance, "holder")
    assert grant.id != expired_id and grant.expires_at is None
    assert len(events_with_action(instance, AuditAction.GRANT_CREATED)) == 1


def test_cli_grant_to_a_deactivated_account_needs_reactivate(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("former", deactivated=True)

    exit_code, output, errors = run_access_command(*grant_arguments("former"))

    assert exit_code == 1
    assert "--reactivate" in errors
    assert grants_of(instance, "former") == []
    assert instance.stored_user("former").deactivated is True


def test_cli_grant_with_reactivate_reactivates_the_account(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("former", deactivated=True)
    instance.grant("former", "user_manager")

    exit_code, output, errors = run_access_command(
        *grant_arguments("former", "admin", "--reactivate")
    )

    assert exit_code == 0, errors
    assert instance.stored_user("former").deactivated is False
    [reactivation] = events_with_action(instance, AuditAction.USER_REACTIVATED)
    assert reactivation.actor_kind == AuditActorKind.CLI
    assert [grant["role"] for grant in reactivation.details["grants_live_again"]] == [
        "user_manager"
    ]
    assert len(events_with_action(instance, AuditAction.GRANT_CREATED)) == 1


def test_cli_reactivates_a_deactivated_admin_who_still_holds_the_role(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("locked_out", deactivated=True)
    grant_id = instance.grant("locked_out", "admin")

    exit_code, output, errors = run_access_command(
        *grant_arguments("locked_out", "admin", "--reactivate")
    )

    assert exit_code == 0, errors
    assert "Reactivated the account 'locked_out'" in output and "already holds" in output
    assert instance.stored_user("locked_out").deactivated is False
    assert [grant.id for grant in grants_of(instance, "locked_out")] == [grant_id]
    assert [event.action for event in instance.audit_events()] == [AuditAction.USER_REACTIVATED]



@pytest.mark.parametrize("role", ["admin", "user_manager"])
def test_cli_reactivate_of_the_config_admin_in_idp_mode_needs_no_end_and_adds_no_grant(
    sqlite_database, monkeypatch, role
):
    instance = Instance(monkeypatch, AccessManagementMode.IDP)
    instance.add_user("admin", deactivated=True)
    config_grant_id = instance.grant("admin", "admin", source="config")

    exit_code, output, errors = run_access_command(
        *grant_arguments("admin", role, "--reactivate")
    )

    assert exit_code == 0, errors
    assert "Reactivated the account 'admin'" in output and "no grant is added" in output
    assert instance.stored_user("admin").deactivated is False
    assert [grant.id for grant in grants_of(instance, "admin")] == [config_grant_id]
    [reactivation] = instance.audit_events()
    assert reactivation.action == AuditAction.USER_REACTIVATED
    assert reactivation.actor_kind == AuditActorKind.CLI and reactivation.actor_user_id is None
    assert reactivation.reason == "Zugang verloren"
    assert access_of(instance, "admin").has_global(Capability.ACCESS_GRANT_GLOBAL)


def test_cli_reactivate_of_an_active_config_admin_changes_nothing(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch, AccessManagementMode.IDP)
    instance.add_user("admin")
    config_grant_id = instance.grant("admin", "admin", source="config")

    exit_code, output, errors = run_access_command(
        *grant_arguments("admin", "admin", "--reactivate")
    )

    assert exit_code == 0, errors
    assert "is active" in output
    assert [grant.id for grant in grants_of(instance, "admin")] == [config_grant_id]
    assert instance.audit_events() == []


def test_cli_reactivate_in_idp_mode_needs_an_end_for_an_account_without_config_admin_grant(
    sqlite_database, monkeypatch
):
    """Reactivating brings back every stored grant, here a manual admin grant without an end.
    In idp mode that is only allowed as a break-glass grant with an end."""
    instance = Instance(monkeypatch, AccessManagementMode.IDP)
    instance.add_user("locked_out", deactivated=True)
    manual_grant_id = instance.grant("locked_out", "admin")

    exit_code, output, errors = run_access_command(
        *grant_arguments("locked_out", "admin", "--reactivate")
    )

    assert exit_code == 1
    assert "--expires" in errors
    assert instance.stored_user("locked_out").deactivated is True
    assert [grant.id for grant in grants_of(instance, "locked_out")] == [manual_grant_id]
    assert instance.audit_events() == []


def test_cli_names_an_unknown_user(sqlite_database, monkeypatch):
    Instance(monkeypatch)

    exit_code, output, errors = run_access_command(*grant_arguments("nobody-like-this"))

    assert exit_code == 1
    assert "'nobody-like-this'" in errors


def test_cli_warns_when_no_administrator_without_end_remains(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("rescued")

    exit_code, output, errors = run_access_command(
        *grant_arguments("rescued", "admin", "--expires", in_days(3))
    )

    assert exit_code == 0, errors
    assert "Warning: no active administrator without an end remains" in output
    assert len(grants_of(instance, "rescued")) == 1


@pytest.mark.parametrize(
    "arguments",
    [
        grant_arguments("anybody", "superuser"),
        grant_arguments("anybody", "interviewer"),
        ["grant", "--user", "anybody", "--role", "admin"],
        [],
    ],
    ids=["unknown_role", "study_role", "no_reason", "no_command"],
)
def test_cli_refuses_other_roles_and_missing_arguments(
    sqlite_database, monkeypatch, capsys, arguments
):
    instance = Instance(monkeypatch)
    instance.add_user("anybody")

    with pytest.raises(SystemExit) as refusal:
        run_access_command(*arguments)

    assert refusal.value.code == 2
    usage = capsys.readouterr().err
    assert "usage:" in usage and "Traceback" not in usage
    if "--role" in arguments and "--reason" in arguments:
        assert all(role in usage for role in ("study_coordinator", "user_manager", "admin"))
    assert grants_of(instance, "anybody") == [] and instance.audit_events() == []


# ── access list ───────────────────────────────────────────────────────────────


def test_cli_list_shows_role_study_key_source_and_expiry(sqlite_database, monkeypatch):
    instance = Instance(monkeypatch)
    instance.add_user("holder")
    instance.add_study()
    study_key = instance.stored_study().key
    instance.grant("holder", "admin")
    instance.grant("holder", "interviewer", scope="study", source="oidc:keycloak")
    instance.grant("holder", "user_manager", expires_at=utc_now() - datetime.timedelta(days=1))

    exit_code, output, errors = run_access_command("list", "--user", "holder")

    assert exit_code == 0, errors
    lines = output.splitlines()
    assert lines[0] == "Grants of 'holder': 3"
    assert any(line.startswith("admin  instance  -  manual  no end") for line in lines)
    assert any(
        line.startswith(f"interviewer  study  {study_key}  oidc:keycloak  no end") for line in lines
    )
    assert any("user_manager" in line and "EXPIRED" in line for line in lines)


# ── access report ─────────────────────────────────────────────────────────────


def provider(name: str, study_permission_mapping: dict):
    return SimpleNamespace(
        STUDY_PERMISSION_MAPPING=study_permission_mapping,
        get_provider_name_slug=lambda: name,
    )


def use_providers(monkeypatch, *providers):
    monkeypatch.setattr(cli, "Config", lambda: SimpleNamespace(AUTH_OIDC_PROVIDERS=list(providers)))


def add_study(instance: Instance, display_name: str, deactivated: bool = False) -> tuple:
    from medlogserver.model.study import Study

    async def insert(session):
        study = Study(display_name=display_name, deactivated=deactivated)
        session.add(study)
        await session.commit()
        return study.id, study.key

    return instance._run(instance._in_session(insert))


def add_migration_event(instance: Instance, name: str, study_id: uuid.UUID, role: str) -> None:
    from medlogserver.model.access_grant import AccessAuditEvent

    async def insert(session):
        session.add(
            AccessAuditEvent(
                actor_kind=AuditActorKind.MIGRATION,
                action=AuditAction.MIGRATED,
                target_user_id=instance.users[name].id,
                study_id=study_id,
                role=role,
            )
        )
        await session.commit()

    instance._run(instance._in_session(insert))


def test_report_lists_manual_grants_on_studies_a_provider_maps(isolated_db, monkeypatch):
    instance = Instance(monkeypatch)
    for name in ("migrated", "added_later", "on_closed", "synced", "old_flag", "elsewhere", "wide"):
        instance.add_user(name)
    mapped_id, mapped_key = add_study(instance, "Mapped by key")
    by_name_id, _ = add_study(instance, "Mapped by name")
    deactivated_id, _ = add_study(instance, "Mapped and closed", deactivated=True)
    unmapped_id, _ = add_study(instance, "Not mapped")
    use_providers(
        monkeypatch,
        provider("keycloak", {mapped_key: {}, "Mapped by name": {}, "Mapped and closed": {}}),
        provider("entra", {mapped_key: {}}),
    )
    instance.study_id = mapped_id
    instance.grant("migrated", "interviewer", scope="study")
    add_migration_event(instance, "migrated", mapped_id, "interviewer")
    instance.grant("synced", "viewer", scope="study", source="oidc:keycloak")
    instance.grant("old_flag", "viewer", scope="study", source="legacy")
    instance.grant("wide", "exporter", scope="all_studies")
    instance.grant("wide", "admin")
    instance.study_id = by_name_id
    instance.grant("added_later", "viewer", scope="study")
    instance.study_id = deactivated_id
    instance.grant("on_closed", "viewer", scope="study")
    instance.study_id = unmapped_id
    instance.grant("elsewhere", "viewer", scope="study")

    exit_code, output, errors = run_access_command("report")

    assert exit_code == 0, errors
    lines = output.splitlines()
    assert lines[0] == "Manual grants on studies an OpenID Connect provider maps: 3"
    [migrated] = [line for line in lines if line.startswith("migrated ")]
    assert "providers: entra,keycloak" in migrated and "from the migration" in migrated
    [added_later] = [line for line in lines if line.startswith("added_later ")]
    assert "providers: keycloak" in added_later and "granted in MedLog" in added_later
    [on_closed] = [line for line in lines if line.startswith("on_closed ")]
    assert "'Mapped and closed'" in on_closed
    listed = ("synced ", "old_flag ", "elsewhere ", "wide ")
    assert not any(line.startswith(listed) for line in lines)


def test_report_warns_about_mapping_keys_without_a_study(sqlite_database, monkeypatch):
    Instance(monkeypatch)
    use_providers(monkeypatch, provider("keycloak", {"no-such-study": {}}))

    exit_code, output, errors = run_access_command("report")

    assert exit_code == 0, errors
    assert "Warning: no study matches the mapping key 'no-such-study'." in output


def test_report_without_study_mapping_says_there_is_nothing_to_review(sqlite_database, monkeypatch):
    Instance(monkeypatch)
    use_providers(monkeypatch, provider("keycloak", {}))

    exit_code, output, errors = run_access_command("report")

    assert exit_code == 0, errors
    assert output == "No OpenID Connect provider maps studies: nothing to review.\n"


def test_access_commands_are_reachable_through_main():
    completed = subprocess.run(
        [sys.executable, "medlogserver/main.py", "access", "grant", "--help"],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert completed.returncode == 0, completed.stderr
    assert "--reason" in completed.stdout and "--reactivate" in completed.stdout


def test_break_glass_instructions_name_the_command_that_works_in_the_container():
    """The Docker image runs `python ./main.py` and installs no `medlogserver` console script.
    An operator locked out of every admin account copies the command from these texts."""
    from medlogserver.config import Config

    descriptions = {name: field.description or "" for name, field in Config.model_fields.items()}
    reference = (BACKEND_DIR.parent.parent / "docs" / "configuration.md").read_text(
        encoding="utf-8"
    )

    for name in ("ACCESS_BREAK_GLASS_MAX_DAYS", "ADMIN_USER_NAME"):
        assert "python ./main.py access grant" in descriptions[name], name
    for text in [*descriptions.values(), reference]:
        assert "medlogserver access" not in text


# ── grant expiry job ──────────────────────────────────────────────────────────


def test_expired_grants_are_removed_with_one_audit_event_each(isolated_db, monkeypatch):
    from medlogserver.worker.tasks.grant_expiry import (
        TaskRemoveExpiredGrants,
        remove_expired_grants,
    )

    instance = Instance(monkeypatch)
    instance.add_user("alice")
    instance.add_user("bob", deactivated=True)
    instance.add_study()
    study_key = instance.stored_study().key
    now = utc_now()
    expired_study_grant = instance.grant(
        "alice", "interviewer", scope="study", expires_at=now - datetime.timedelta(hours=1)
    )
    # the only admin, of a deactivated account, ending exactly now: the resolver ignores it
    # already, so the job removes it too
    ending_admin_grant = instance.grant("bob", "admin", expires_at=now)
    running = instance.grant(
        "alice", "exporter", scope="all_studies", expires_at=now + datetime.timedelta(seconds=1)
    )
    permanent = instance.grant("alice", "viewer", scope="study")

    removed = instance._run(remove_expired_grants(now=now))

    assert removed == 2
    assert instance.grant_ids() == {running, permanent}
    events = {event.details["grant_id"]: event for event in instance.audit_events()}
    assert set(events) == {str(expired_study_grant), str(ending_admin_grant)}
    for event in events.values():
        assert (event.action, event.actor_kind) == (
            AuditAction.GRANT_EXPIRED,
            AuditActorKind.SYSTEM,
        )
        assert event.actor_user_id is None and event.actor_token_id is None
    study_event = events[str(expired_study_grant)]
    assert (study_event.target_user_id, study_event.role) == (
        instance.users["alice"].id,
        "interviewer",
    )
    assert study_event.details["study_key"] == study_key
    assert events[str(ending_admin_grant)].details["user_name"] == "bob"
    assert "study_key" not in events[str(ending_admin_grant)].details

    instance._run(TaskRemoveExpiredGrants().work())

    assert instance.grant_ids() == {running, permanent}
    assert len(instance.audit_events()) == 2


EXPIRY_JOB_ID = uuid.UUID("8f3e6b2a-5d41-4c7e-9a0b-2e7d1c4f6a93")


def test_grant_expiry_job_is_one_of_the_default_jobs(sqlite_database, monkeypatch):
    from sqlmodel import select

    from medlogserver.model.worker_job import WorkerJob
    from medlogserver.worker.task import TaskBase
    from medlogserver.worker.tasks import Tasks, import_task_class
    from medlogserver.worker.tasks.provisioning_data_loader import DataProvisioner

    default_data_path = BACKEND_DIR / "medlogserver" / "default_data.yaml"
    [jobs] = [
        item["medlogserver.model.worker_job.WorkerJobCreate"]
        for item in yaml.safe_load(default_data_path.read_text())["items"]
        if "medlogserver.model.worker_job.WorkerJobCreate" in item
    ]
    [expiry_job] = [job for job in jobs if job["task_name"] == "REMOVE_EXPIRED_GRANTS"]
    assert uuid.UUID(expiry_job["id"]) == EXPIRY_JOB_ID
    assert expiry_job["tags"] == ["background-job"] and expiry_job["interval_params"] == {"days": 1}
    assert len({job["id"] for job in jobs}) == len(jobs)
    for job in jobs:
        assert issubclass(import_task_class(Tasks[job["task_name"]].value), TaskBase)

    instance = Instance(monkeypatch)
    for _ in range(2):
        instance._run(DataProvisioner(default_data_path).run())

    async def expiry_jobs(session):
        query = select(WorkerJob).where(WorkerJob.id == EXPIRY_JOB_ID)
        return list((await session.exec(query)).all())

    assert len(instance._run(instance._in_session(expiry_jobs))) == 1


# ── entry point ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "arguments, expected_target",
    [
        ([], "start"),
        (["--run_worker_only"], "run_background_worker"),
        (["--setup_database_only"], "run_db_migrations"),
        (["--set_version_file"], "write_version_file"),
    ],
)
def test_server_start_without_arguments_is_unchanged(monkeypatch, arguments, expected_target):
    from medlogserver import main as main_module
    from medlogserver import run_db_migrations, utils
    from medlogserver.worker import worker

    called = []

    def record(name):
        def target(*args, **kwargs):
            called.append(name)
            return SimpleNamespace(read_text=lambda: "", absolute=lambda: "")

        return target

    monkeypatch.setattr(main_module, "start", record("start"))
    monkeypatch.setattr(worker, "run_background_worker", record("run_background_worker"))
    monkeypatch.setattr(run_db_migrations, "run_db_migrations", record("run_db_migrations"))
    monkeypatch.setattr(utils, "write_version_file", record("write_version_file"))
    monkeypatch.setattr(cli, "run_access_command", record("run_access_command"))

    try:
        main_module.main(arguments)
    except SystemExit:
        pass

    assert called == [expected_target]
