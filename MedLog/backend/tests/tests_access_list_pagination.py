"""The user directory and the audit log page like every other list: offset, limit, order_by
and order_desc, with order_by limited to the fields of the listed items.

In-process through the real routers (see `access_instance.py`).
"""

import datetime

import pytest

from access_instance import Instance
from isolated_db import isolated_db  # noqa: F401

pytestmark = pytest.mark.no_live_server

START = datetime.datetime(2026, 12, 1, 9, 0, 0)


def _admin_instance(monkeypatch) -> Instance:
    instance = Instance(monkeypatch)
    instance.add_user("admin")
    instance.grant("admin", "admin")
    return instance


def _get_items(instance: Instance, path: str, **query) -> dict:
    response = instance.as_user("admin").get(path, params=query)
    assert response.status_code == 200, response.text
    return response.json()


def _add_directory_users(instance: Instance) -> None:
    for user_name, display_name in (("seite-b", "Anna"), ("seite-a", "Carla"), ("seite-c", "Berta")):
        instance.add_user(user_name, display_name=display_name)


def test_user_directory_lists_by_user_name_unless_asked_for_another_order(
    isolated_db, monkeypatch
):
    instance = _admin_instance(monkeypatch)
    _add_directory_users(instance)

    def user_names(**query) -> list:
        listed = _get_items(instance, "/api/user/directory", q="seite", **query)
        return [entry["user_name"] for entry in listed["items"]]

    assert user_names() == ["seite-a", "seite-b", "seite-c"]
    assert user_names(order_by="display_name") == ["seite-b", "seite-c", "seite-a"]
    assert user_names(order_by="display_name", order_desc=True) == [
        "seite-a",
        "seite-c",
        "seite-b",
    ]


def test_user_directory_pages_with_offset_and_limit_without_an_upper_bound(
    isolated_db, monkeypatch
):
    instance = _admin_instance(monkeypatch)
    _add_directory_users(instance)

    first_page = _get_items(instance, "/api/user/directory", q="seite", limit=2, offset=0)
    second_page = _get_items(instance, "/api/user/directory", q="seite", limit=2, offset=2)
    everything = _get_items(instance, "/api/user/directory", q="seite", limit=1000)

    assert (first_page["total_count"], first_page["offset"], first_page["count"]) == (3, 0, 2)
    assert (second_page["offset"], second_page["count"]) == (2, 1)
    assert [entry["user_name"] for entry in first_page["items"] + second_page["items"]] == [
        entry["user_name"] for entry in everything["items"]
    ]


@pytest.mark.parametrize(
    "order_by",
    ["email", "roles", "user_name; DROP TABLE user"],
    ids=["field the directory hides", "unknown field", "sql"],
)
def test_user_directory_can_only_be_sorted_by_the_fields_it_shows(
    isolated_db, monkeypatch, order_by
):
    instance = _admin_instance(monkeypatch)
    response = instance.as_user("admin").get("/api/user/directory", params={"order_by": order_by})
    assert response.status_code == 422, response.text


def test_audit_log_lists_newest_first_unless_asked_for_another_order(isolated_db, monkeypatch):
    instance = _admin_instance(monkeypatch)
    oldest = instance.add_audit_event("grant_created", START)
    middle = instance.add_audit_event("user_created", START + datetime.timedelta(minutes=1))
    newest = instance.add_audit_event("grant_revoked", START + datetime.timedelta(minutes=2))

    def event_ids(**query) -> list:
        return [event["id"] for event in _get_items(instance, "/api/access/audit", **query)["items"]]

    assert event_ids() == [str(newest), str(middle), str(oldest)]
    assert event_ids(order_desc=False) == [str(oldest), str(middle), str(newest)]
    assert event_ids(order_by="action", order_desc=False) == [
        str(oldest),
        str(newest),
        str(middle),
    ]


def test_audit_log_pages_events_of_the_same_time_without_repeating_or_skipping_one(
    isolated_db, monkeypatch
):
    instance = _admin_instance(monkeypatch)
    event_ids = {instance.add_audit_event("grant_created", START) for _ in range(5)}

    pages = [
        _get_items(instance, "/api/access/audit", limit=2, offset=offset)
        for offset in (0, 2, 4)
    ]
    paged_ids = [event["id"] for page in pages for event in page["items"]]

    assert sorted(paged_ids) == sorted(str(event_id) for event_id in event_ids)
    assert [page["offset"] for page in pages] == [0, 2, 4]
    assert all(page["total_count"] == 5 for page in pages)


def test_audit_log_takes_a_limit_beyond_the_former_maximum(isolated_db, monkeypatch):
    instance = _admin_instance(monkeypatch)
    instance.add_audit_event("grant_created", START)
    listed = _get_items(instance, "/api/access/audit", limit=5000)
    assert listed["count"] == 1


@pytest.mark.parametrize(
    "order_by",
    ["details", "unknown_field", "at; DROP TABLE access_audit_event"],
    ids=["json field", "unknown field", "sql"],
)
def test_audit_log_can_only_be_sorted_by_sortable_event_fields(
    isolated_db, monkeypatch, order_by
):
    instance = _admin_instance(monkeypatch)
    response = instance.as_user("admin").get("/api/access/audit", params={"order_by": order_by})
    assert response.status_code == 422, response.text
