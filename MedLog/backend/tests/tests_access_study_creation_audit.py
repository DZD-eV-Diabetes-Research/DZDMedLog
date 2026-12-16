"""Every new study leaves a `study_created` audit event, also one that starts open.

In-process through the real study router (see `access_instance.py`); the creation by the
OpenID Connect study mapping is tested in `tests_oidc_sync.py`.
"""

import pytest

from access_instance import Instance
from isolated_db import isolated_db  # noqa: F401

pytestmark = pytest.mark.no_live_server


def _admin_instance(monkeypatch) -> Instance:
    instance = Instance(monkeypatch)
    instance.add_user("admin")
    instance.grant("admin", "admin")
    return instance


def test_creating_an_open_study_records_who_created_it_and_that_it_is_open(
    isolated_db, monkeypatch
):
    instance = _admin_instance(monkeypatch)
    response = instance.as_user("admin").post(
        "/api/study", json={"display_name": "Offene Studie", "no_permissions": True}
    )
    assert response.status_code == 200, response.text
    study = response.json()

    [event] = instance.audit_events()
    assert event.action == "study_created"
    assert event.actor_kind == "user"
    assert event.actor_user_id == instance.users["admin"].id
    assert str(event.study_id) == study["id"]
    assert event.details == {"study_key": study["key"], "no_permissions": True}


def test_cloning_a_study_records_the_clone_and_its_source(isolated_db, monkeypatch):
    instance = _admin_instance(monkeypatch)
    source_study_id = instance.add_study()
    source_study = instance.stored_study()
    response = instance.as_user("admin").post(
        f"/api/study/{source_study_id}/clone", json={"display_name": "Klon"}
    )
    assert response.status_code == 200, response.text
    clone = response.json()

    [event] = instance.audit_events()
    assert event.action == "study_created"
    assert event.actor_user_id == instance.users["admin"].id
    assert str(event.study_id) == clone["id"]
    assert event.details == {
        "study_key": clone["key"],
        "no_permissions": clone["no_permissions"],
        "cloned_from_study_id": str(source_study_id),
        "cloned_from_study_key": source_study.key,
    }


def test_refused_study_creation_writes_no_audit_event(isolated_db, monkeypatch):
    instance = _admin_instance(monkeypatch)
    client = instance.as_user("admin")
    assert client.post("/api/study", json={"display_name": "Doppelt"}).status_code == 200
    taken = client.post("/api/study", json={"display_name": "Doppelt"})
    assert taken.status_code == 409, taken.text
    assert [event.action for event in instance.audit_events()] == ["study_created"]
