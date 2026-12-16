"""What the access API tells a user about their own rights: catalog, `/user/me/access` and
`/study/{id}/access/me`.

Live server. The test instance configures an OIDC role mapping, so rights are managed in
`mixed` mode there.
"""

import datetime
import uuid
from dataclasses import dataclass

import pytest
from medlogserver.access.capabilities import CAPABILITIES
from medlogserver.access.errors import role_labels_providing
from medlogserver.access.roles import BUILTIN_ROLES

from access_test_helpers import (
    ANONYMOUS,
    Actor,
    admin_actor,
    assert_not_found,
    assert_status,
    call,
    create_actor,
    grant_role_directly,
    unique_name,
    utc_now,
)
from utils import create_test_study, req


@dataclass
class World:
    study_a: uuid.UUID
    study_b: uuid.UUID
    deactivated_study: uuid.UUID
    actors: dict[str, Actor]


@pytest.fixture(scope="module")
def world():
    study_a = create_test_study(study_name=unique_name("Access Me A")).study.id
    study_b = create_test_study(study_name=unique_name("Access Me B")).study.id
    deactivated_study = create_test_study(study_name=unique_name("Access Me D")).study.id
    actors = {"admin": admin_actor()}
    for label in (
        "interviewer",
        "study_admin",
        "exporter_all",
        "coordinator",
        "user_manager",
        "legacy_user_manager",
        "legacy_study_admin",
        "study_admin_of_deactivated",
    ):
        actors[label] = create_actor(label)
    grant_role_directly(actors["interviewer"], "interviewer", study_id=study_a)
    grant_role_directly(actors["interviewer"], "interviewer", study_id=deactivated_study)
    grant_role_directly(
        actors["interviewer"],
        "viewer",
        study_id=study_b,
        expires_at=datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        - datetime.timedelta(hours=1),
    )
    grant_role_directly(actors["study_admin"], "study_admin", study_id=study_a)
    grant_role_directly(actors["exporter_all"], "exporter", scope="all_studies")
    grant_role_directly(actors["coordinator"], "study_coordinator", scope="instance")
    grant_role_directly(actors["user_manager"], "user_manager", scope="instance")
    grant_role_directly(
        actors["study_admin"],
        "viewer",
        study_id=study_b,
        expires_at=(utc_now() + datetime.timedelta(days=2)).replace(microsecond=0),
    )
    grant_role_directly(
        actors["study_admin_of_deactivated"], "study_admin", study_id=deactivated_study
    )
    grant_role_directly(
        actors["legacy_user_manager"], "user_manager", scope="instance", source="legacy"
    )
    grant_role_directly(
        actors["legacy_study_admin"], "study_admin", study_id=study_a, source="legacy"
    )
    req(f"api/study/{deactivated_study}", method="patch", b={"deactivated": True})
    yield World(study_a, study_b, deactivated_study, actors)


def _my_access(actor: Actor) -> dict:
    return assert_status(call(actor, "get", "api/user/me/access"), 200, actor.label)


def _roles_of(study_access: dict) -> set:
    return {(role["role"], role["scope"], role["source"]) for role in study_access["roles"]}


def test_my_access_lists_only_visible_studies_with_capabilities_and_role_sources(world):
    access = _my_access(world.actors["interviewer"])
    assert access["user_id"] == str(world.actors["interviewer"].user_id)
    assert access["mode"] == "mixed"
    studies = access["studies"]

    study_a = studies[str(world.study_a)]
    assert set(study_a["capabilities"]) == {"study.view", "data.read", "data.write"}
    assert study_a["suppressed_by_deactivation"] == []
    assert _roles_of(study_a) == {("interviewer", "study", "manual")}
    assert study_a["roles"][0]["grant_id"], "a stored grant is reported with its id"

    # the viewer grant on B is expired
    assert str(world.study_b) not in studies
    # any other listed study is open to everyone
    for study_id, study_access in studies.items():
        if study_id not in (str(world.study_a), str(world.deactivated_study)):
            assert study_access["no_permissions"], study_access

    assert access["instance"] == {"roles": [], "capabilities": []}
    assert access["all_studies"] == {"roles": [], "capabilities": []}
    assert access["can_use_user_directory"] is False


def test_my_access_reports_capabilities_suppressed_by_a_deactivated_study(world):
    study = _my_access(world.actors["interviewer"])["studies"][str(world.deactivated_study)]
    assert study["deactivated"] is True
    assert set(study["capabilities"]) == {"study.view", "data.read"}
    assert study["suppressed_by_deactivation"] == ["data.write"]


def test_my_access_reports_all_studies_and_instance_roles(world):
    exporter = _my_access(world.actors["exporter_all"])
    assert set(exporter["all_studies"]["capabilities"]) == {
        "study.view",
        "data.read",
        "export.run",
    }
    assert [role["role"] for role in exporter["all_studies"]["roles"]] == ["exporter"]
    assert exporter["instance"]["capabilities"] == []
    for study_id in (world.study_a, world.study_b, world.deactivated_study):
        assert "export.run" in exporter["studies"][str(study_id)]["capabilities"]

    coordinator = _my_access(world.actors["coordinator"])
    assert coordinator["instance"]["capabilities"] == ["study.create"]
    assert [role["role"] for role in coordinator["instance"]["roles"]] == ["study_coordinator"]
    study_a = coordinator["studies"][str(world.study_a)]
    assert set(study_a["capabilities"]) == {"study.view", "study.configure", "access.manage"}
    assert ("study_coordinator", "instance", "manual") in _roles_of(study_a)


def test_migrated_grants_of_unclear_origin_are_reported_as_legacy(world):
    user_manager = _my_access(world.actors["legacy_user_manager"])
    [role] = user_manager["instance"]["roles"]
    assert (role["role"], role["source"]) == ("user_manager", "legacy")
    assert role["grant_id"]
    assert "user.manage" in user_manager["instance"]["capabilities"]

    study_admin = _my_access(world.actors["legacy_study_admin"])["studies"][str(world.study_a)]
    assert _roles_of(study_admin) == {("study_admin", "study", "legacy")}
    assert study_admin["roles"][0]["grant_id"]
    assert "access.manage" in study_admin["capabilities"]


def test_expiring_grant_is_reported_with_its_end(world):
    study_b = _my_access(world.actors["study_admin"])["studies"][str(world.study_b)]
    [role] = study_b["roles"]
    assert role["role"] == "viewer" and role["grant_id"]
    ends = datetime.datetime.fromisoformat(role["expires_at"]).replace(tzinfo=None)
    assert datetime.timedelta(days=1) < ends - utc_now() < datetime.timedelta(days=3)


def test_study_admin_of_a_deactivated_study_keeps_managing_access_and_exporting(world):
    actor = world.actors["study_admin_of_deactivated"]
    for study in (
        _my_access(actor)["studies"][str(world.deactivated_study)],
        assert_status(call(actor, "get", f"api/study/{world.deactivated_study}/access/me"), 200),
    ):
        assert {"study.view", "access.manage", "export.run"} <= set(study["capabilities"])
        assert {"data.write", "data.manage"} <= set(study["suppressed_by_deactivation"])
        assert not {"data.write", "data.manage"} & set(study["capabilities"])


def test_rights_on_an_open_study_are_reported_as_open_access(
    world, close_opened_studies_afterwards
):
    open_study = create_test_study(study_name=unique_name("Access Me Open")).study.id
    close_opened_studies_afterwards.append(open_study)
    req(f"api/study/{open_study}", method="patch", b={"no_permissions": True})
    interviewer = world.actors["interviewer"]
    expected = {("interviewer", "study", "open_access"), ("exporter", "study", "open_access")}

    listed = _my_access(interviewer)["studies"][str(open_study)]
    single = assert_status(call(interviewer, "get", f"api/study/{open_study}/access/me"), 200)

    for study in (listed, single):
        assert study["no_permissions"] is True
        assert _roles_of(study) == expected
        assert all(role["grant_id"] is None for role in study["roles"])


@pytest.mark.parametrize(
    "actor_label, can_use",
    [
        ("interviewer", False),
        ("exporter_all", False),
        ("study_admin", True),
        ("coordinator", True),
        ("user_manager", True),
        ("legacy_user_manager", True),
        ("legacy_study_admin", True),
        ("admin", True),
    ],
)
def test_user_directory_is_offered_to_user_readers_and_access_managers(world, actor_label, can_use):
    assert _my_access(world.actors[actor_label])["can_use_user_directory"] is can_use


def test_study_access_me_shows_one_visible_study_and_hides_others(world):
    interviewer = world.actors["interviewer"]
    study = assert_status(
        call(interviewer, "get", f"api/study/{world.study_a}/access/me"), 200, "own study"
    )
    assert study["study_id"] == str(world.study_a)
    assert set(study["capabilities"]) == {"study.view", "data.read", "data.write"}
    assert_not_found(call(interviewer, "get", f"api/study/{world.study_b}/access/me"))
    assert_not_found(call(interviewer, "get", f"api/study/{uuid.uuid4()}/access/me"))


@pytest.mark.parametrize(
    "path", ["api/access/catalog", "api/user/me/access", "api/study/{study_id}/access/me"]
)
def test_access_api_needs_a_login(world, path):
    response = call(ANONYMOUS, "get", path.format(study_id=world.study_a))
    assert_status(response, 401, path)


def test_catalog_lists_every_capability_and_role_with_german_labels(world):
    catalog = assert_status(call(world.actors["interviewer"], "get", "api/access/catalog"), 200)
    capabilities = {capability["key"]: capability for capability in catalog["capabilities"]}
    assert set(capabilities) == {str(key) for key in CAPABILITIES}
    for key, info in CAPABILITIES.items():
        assert capabilities[str(key)]["label"] == info.label
        assert capabilities[str(key)]["roles_providing_it"] == role_labels_providing(key)
    roles = {role["key"]: role for role in catalog["roles"]}
    assert list(roles) == [role.key for role in BUILTIN_ROLES]
    assert roles["exporter"]["label"] == "Datenexport"
    assert set(roles["exporter"]["capabilities"]) == {"study.view", "data.read", "export.run"}


STUDY_ROLE_ONLY_ON_STUDIES = {"study": True, "all_studies": False}


@pytest.mark.parametrize(
    "actor_label, study_role_grantable, instance_role_grantable",
    [
        ("interviewer", {"study": False, "all_studies": False}, {"instance": False}),
        ("study_admin", STUDY_ROLE_ONLY_ON_STUDIES, {"instance": False}),
        ("coordinator", STUDY_ROLE_ONLY_ON_STUDIES, {"instance": False}),
        ("user_manager", STUDY_ROLE_ONLY_ON_STUDIES, {"instance": False}),
        ("admin", {"study": True, "all_studies": True}, {"instance": True}),
    ],
)
def test_catalog_says_which_roles_the_caller_may_grant_in_which_scope(
    world, actor_label, study_role_grantable, instance_role_grantable
):
    catalog = assert_status(call(world.actors[actor_label], "get", "api/access/catalog"), 200)
    for role in catalog["roles"]:
        expected = (
            instance_role_grantable
            if role["allowed_scopes"] == ["instance"]
            else study_role_grantable
        )
        assert role["grantable_by_me"] == expected, (actor_label, role["key"])
