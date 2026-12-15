"""The study key through the API: chosen at creation, shown everywhere, changed only by admin.

Live server. Every test creates the studies it changes. Model validation and the conflict
classification of the database layer are tested without a server in `tests_study_key.py`.
"""

import uuid
from dataclasses import dataclass

import pytest

from access_test_helpers import (
    Actor,
    admin_actor,
    assert_not_found,
    assert_refused,
    assert_status,
    call,
    create_actor,
    grant_role_directly,
    list_audit_events,
    unique_name,
)
from medlogserver.model.study import study_key_base


@dataclass
class World:
    actors: dict[str, Actor]


@pytest.fixture(scope="module")
def world():
    actors = {"admin": admin_actor()}
    for label in ("coordinator", "study_admin", "interviewer", "nobody"):
        actors[label] = create_actor(label)
    grant_role_directly(actors["coordinator"], "study_coordinator", scope="instance")
    yield World(actors)


def _unique_key(label: str) -> str:
    return f"{label}-{uuid.uuid4().hex[:8]}"


def _create_study(actor: Actor, **body) -> dict:
    body.setdefault("display_name", unique_name("Schlüsselstudie"))
    return assert_status(call(actor, "post", "api/study", body=body), 200)


def _listed_study(actor: Actor, study_id: str) -> dict:
    studies = assert_status(
        call(actor, "get", "api/study", query={"limit": 100000, "show_deactived": True}), 200
    )
    return next(study for study in studies["items"] if study["id"] == study_id)


def test_study_key_is_shown_everywhere_and_survives_a_rename(world):
    admin = world.actors["admin"]
    display_name = f"Größe Studie {uuid.uuid4().hex[:8]}"
    created = _create_study(admin, display_name=display_name)
    assert created["key"] == study_key_base(display_name)
    assert _listed_study(admin, created["id"])["key"] == created["key"]

    renamed = assert_status(
        call(
            admin, "patch", f"api/study/{created['id']}", body={"display_name": unique_name("Neu")}
        ),
        200,
    )
    assert renamed["key"] == created["key"]
    assert _listed_study(admin, created["id"])["key"] == created["key"]


@pytest.mark.parametrize("actor_label", ["admin", "coordinator"])
def test_study_creators_choose_the_key_at_creation(world, actor_label):
    actor = world.actors[actor_label]
    chosen_key = _unique_key("eigen")
    source = _create_study(actor, key=chosen_key)
    assert source["key"] == chosen_key

    clone_key = _unique_key("klon")
    clone = assert_status(
        call(
            actor,
            "post",
            f"api/study/{source['id']}/clone",
            body={"display_name": unique_name("Klon"), "key": clone_key},
        ),
        200,
    )
    assert clone["key"] == clone_key

    clone_name = unique_name("Klon ohne Schlüssel")
    derived = assert_status(
        call(actor, "post", f"api/study/{source['id']}/clone", body={"display_name": clone_name}),
        200,
    )
    assert derived["key"] == study_key_base(clone_name)
    assert derived["key"] != source["key"]


def test_key_conflicts_are_told_apart_from_name_conflicts(world):
    admin = world.actors["admin"]
    first = _create_study(admin, key=_unique_key("erste"))
    deactivated = _create_study(admin, key=_unique_key("deaktiviert"))
    assert_status(
        call(admin, "patch", f"api/study/{deactivated['id']}", body={"deactivated": True}), 200
    )
    third = _create_study(admin)
    studies_before = assert_status(
        call(admin, "get", "api/study", query={"limit": 100000, "show_deactived": True}), 200
    )["total_count"]

    def conflict(response) -> str:
        return assert_status(response, 409)["detail"]

    name_conflict = conflict(
        call(
            admin,
            "post",
            "api/study",
            body={"display_name": first["display_name"], "key": _unique_key("neu")},
        )
    )
    assert first["display_name"] in name_conflict
    for taken_key in (first["key"], deactivated["key"]):
        key_conflict = conflict(
            call(
                admin,
                "post",
                "api/study",
                body={"display_name": unique_name("Neu"), "key": taken_key},
            )
        )
        assert taken_key in key_conflict
        assert key_conflict != name_conflict.replace(first["display_name"], taken_key)
    clone_path = f"api/study/{third['id']}/clone"
    assert first["display_name"] in conflict(
        call(admin, "post", clone_path, body={"display_name": first["display_name"]})
    )
    assert first["key"] in conflict(
        call(
            admin,
            "post",
            clone_path,
            body={"display_name": unique_name("Klon"), "key": first["key"]},
        )
    )
    assert first["key"] in conflict(
        call(
            admin,
            "patch",
            f"api/study/{third['id']}",
            body={"key": first["key"]},
            query={"confirm_key_change": True},
        )
    )
    assert_status(
        call(admin, "post", "api/study", body={"display_name": unique_name("X"), "key": "Bad Key"}),
        422,
    )
    studies_after = assert_status(
        call(admin, "get", "api/study", query={"limit": 100000, "show_deactived": True}), 200
    )["total_count"]
    assert studies_after == studies_before, "a refused request must not leave a study behind"
    assert _listed_study(admin, third["id"])["key"] == third["key"]

    # A name whose slug is taken gets a numbered key instead of a conflict.
    same_slug = _create_study(admin, display_name=first["key"].upper())
    assert same_slug["key"] == f"{first['key']}-2"


def _patch_key(actor: Actor, study_id: str, body: dict, confirmed: bool):
    query = {"confirm_key_change": True} if confirmed else None
    return call(actor, "patch", f"api/study/{study_id}", body=body, query=query)


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("actor_label", ["coordinator", "study_admin"])
def test_only_admin_changes_the_study_key(world, actor_label, confirmed):
    admin = world.actors["admin"]
    study = _create_study(admin)
    grant_role_directly(world.actors["study_admin"], "study_admin", study_id=uuid.UUID(study["id"]))
    actor = world.actors[actor_label]
    new_key = _unique_key("neu")

    assert_refused(
        _patch_key(actor, study["id"], {"key": new_key}, confirmed),
        "missing_capability",
        missing_capability="access.grant_global",
    )
    assert_refused(
        _patch_key(actor, study["id"], {"display_name": "Nie", "key": new_key}, confirmed),
        "missing_capability",
        missing_capability="access.grant_global",
    )
    unchanged = _listed_study(admin, study["id"])
    assert (unchanged["key"], unchanged["display_name"]) == (study["key"], study["display_name"])

    resent = _patch_key(
        actor, study["id"], {"display_name": unique_name("Umbenannt"), "key": study["key"]}, False
    )
    assert assert_status(resent, 200)["key"] == study["key"]


def test_admin_changes_the_study_key_only_with_confirmation(world):
    admin = world.actors["admin"]
    study = _create_study(admin)
    new_key = _unique_key("neu")

    refusal = assert_status(_patch_key(admin, study["id"], {"key": new_key}, False), 409)
    assert "confirm_key_change" in refusal["detail"]["message"]
    assert refusal["detail"]["current_key"] == study["key"]
    assert refusal["detail"]["requested_key"] == new_key
    assert _listed_study(admin, study["id"])["key"] == study["key"]
    assert list_audit_events(study_id=uuid.UUID(study["id"]), action="study_key_changed") == []

    changed = assert_status(_patch_key(admin, study["id"], {"key": new_key}, True), 200)
    assert changed["key"] == new_key
    assert _listed_study(admin, study["id"])["key"] == new_key
    (event,) = list_audit_events(study_id=uuid.UUID(study["id"]), action="study_key_changed")
    assert event["details"] == {
        "study_key": study["key"],
        "old_key": study["key"],
        "new_key": new_key,
    }
    assert event["actor_kind"] == "user"


@pytest.mark.parametrize("actor_label, expected", [("interviewer", 403), ("nobody", 404)])
def test_study_key_change_needs_study_configure_first(world, actor_label, expected):
    admin = world.actors["admin"]
    study = _create_study(admin)
    grant_role_directly(world.actors["interviewer"], "interviewer", study_id=uuid.UUID(study["id"]))
    response = _patch_key(world.actors[actor_label], study["id"], {"key": _unique_key("x")}, True)
    if expected == 404:
        assert_not_found(response)
    else:
        assert_refused(response, "missing_capability", missing_capability="study.configure")
    assert _listed_study(admin, study["id"])["key"] == study["key"]
