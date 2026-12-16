"""The user directory, the audit log, the grant list and the access list of a study page like
every other list: offset, limit, order_by and order_desc, with order_by limited to the fields of
the listed items, and the answer in the shared format (total_count, offset, count, items).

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


# ── grants ────────────────────────────────────────────────────────────────────

GRANT_FIELDS_STORED_IN_THE_DATABASE = [
    "id",
    "user_id",
    "role",
    "scope",
    "study_id",
    "source",
    "expires_at",
    "granted_by_user_id",
    "granted_at",
    "reason",
]


def _instance_with_study_grants(monkeypatch, open_study: bool = False) -> Instance:
    """An admin and three holders of study roles, added out of name order."""
    instance = _admin_instance(monkeypatch)
    instance.add_study(no_permissions=open_study)
    for user_name, role in (
        ("holder-b", "viewer"),
        ("holder-a", "interviewer"),
        ("holder-c", "exporter"),
    ):
        instance.add_user(user_name)
        instance.grant(user_name, role, scope="study")
    return instance


def _grant_holders(instance: Instance, **query) -> list:
    listed = _get_items(instance, "/api/access/grants", study_id=str(instance.study_id), **query)
    return [grant["user"]["user_name"] for grant in listed["items"]]


def test_grant_list_answers_in_the_shared_paginated_format(isolated_db, monkeypatch):
    instance = _instance_with_study_grants(monkeypatch)
    study_id = str(instance.study_id)

    first_page = _get_items(instance, "/api/access/grants", study_id=study_id, limit=2)
    second_page = _get_items(instance, "/api/access/grants", study_id=study_id, limit=2, offset=2)
    everything = _get_items(instance, "/api/access/grants", study_id=study_id)

    assert set(first_page) == {"total_count", "offset", "count", "items"}
    assert (first_page["total_count"], first_page["offset"], first_page["count"]) == (3, 0, 2)
    assert (second_page["total_count"], second_page["offset"], second_page["count"]) == (3, 2, 1)
    assert first_page["items"] + second_page["items"] == everything["items"]


def test_grant_list_counts_only_the_grants_the_filters_and_the_caller_may_see(
    isolated_db, monkeypatch
):
    instance = _instance_with_study_grants(monkeypatch)
    instance.add_user("study-admin")
    instance.grant("study-admin", "study_admin", scope="study")

    listed = _get_items(instance, "/api/access/grants", user_id=str(instance.users["holder-a"].id))
    assert (listed["total_count"], listed["count"]) == (1, 1)
    # The study admin sees the grants on its study, but not the instance role of the admin.
    response = instance.as_user("study-admin").get("/api/access/grants", params={"limit": 1})
    assert response.status_code == 200, response.text
    assert response.json()["total_count"] == 4


def test_grant_list_lists_by_user_name_unless_asked_for_another_order(isolated_db, monkeypatch):
    instance = _instance_with_study_grants(monkeypatch)

    assert _grant_holders(instance) == ["holder-a", "holder-b", "holder-c"]
    assert _grant_holders(instance, order_desc=True) == ["holder-c", "holder-b", "holder-a"]
    # exporter, interviewer, viewer
    assert _grant_holders(instance, order_by="role") == ["holder-c", "holder-a", "holder-b"]
    assert _grant_holders(instance, order_by="role", order_desc=True) == [
        "holder-b",
        "holder-a",
        "holder-c",
    ]


def test_grant_list_can_be_sorted_by_every_field_stored_with_the_grant(isolated_db, monkeypatch):
    instance = _instance_with_study_grants(monkeypatch)
    for order_by in GRANT_FIELDS_STORED_IN_THE_DATABASE:
        for order_desc in (False, True):
            listed = _get_items(
                instance, "/api/access/grants", order_by=order_by, order_desc=order_desc
            )
            assert listed["total_count"] == 4, (order_by, order_desc)


@pytest.mark.parametrize(
    "order_by",
    [
        "user",
        "role_label",
        "study_name",
        "is_expired",
        "revocable_by_me",
        "not_revocable_reason",
        "role; DROP TABLE access_grant",
    ],
)
def test_grant_list_can_not_be_sorted_by_fields_filled_in_after_the_query(
    isolated_db, monkeypatch, order_by
):
    instance = _admin_instance(monkeypatch)
    response = instance.as_user("admin").get("/api/access/grants", params={"order_by": order_by})
    assert response.status_code == 422, response.text


# ── access list of a study ────────────────────────────────────────────────────


def _study_access_rows(instance: Instance, **query) -> dict:
    return _get_items(instance, f"/api/study/{instance.study_id}/access", **query)


def _holders_and_roles(listed: dict) -> list:
    return [(row["holder_label"], row["role"]) for row in listed["items"]]


def test_study_access_list_answers_in_the_shared_paginated_format(isolated_db, monkeypatch):
    instance = _instance_with_study_grants(monkeypatch, open_study=True)

    everything = _study_access_rows(instance)
    pages = [_study_access_rows(instance, limit=2, offset=offset) for offset in (0, 2, 4)]

    assert set(everything) == {"total_count", "offset", "count", "items"}
    # the admin, three holders and the two rows of the open study
    assert (everything["total_count"], everything["count"]) == (6, 6)
    assert [(page["total_count"], page["offset"], page["count"]) for page in pages] == [
        (6, 0, 2),
        (6, 2, 2),
        (6, 4, 2),
    ]
    assert [row for page in pages for row in page["items"]] == everything["items"]


def test_study_access_list_lists_by_user_name_with_the_open_study_rows_last_by_default(
    isolated_db, monkeypatch
):
    instance = _instance_with_study_grants(monkeypatch, open_study=True)
    open_study_rows = [
        ("Alle angemeldeten Benutzer (offene Studie)", "interviewer"),
        ("Alle angemeldeten Benutzer (offene Studie)", "exporter"),
    ]
    holder_rows = [
        ("admin", "admin"),
        ("holder-a", "interviewer"),
        ("holder-b", "viewer"),
        ("holder-c", "exporter"),
    ]

    assert _holders_and_roles(_study_access_rows(instance)) == holder_rows + open_study_rows
    assert _holders_and_roles(_study_access_rows(instance, order_desc=True)) == list(
        reversed(holder_rows + open_study_rows)
    )


def test_study_access_list_honours_order_by_and_order_desc(isolated_db, monkeypatch):
    instance = _instance_with_study_grants(monkeypatch, open_study=True)
    instance.add_user("holder-d")
    instance.grant(
        "holder-d", "viewer", scope="study", expires_at=START + datetime.timedelta(days=365 * 100)
    )

    by_role = _holders_and_roles(_study_access_rows(instance, order_by="role"))
    assert [role for _, role in by_role] == sorted(role for _, role in by_role)
    # Rows of equal role keep the default order: user name, open study rows last.
    assert [holder for holder, role in by_role if role == "interviewer"] == [
        "holder-a",
        "Alle angemeldeten Benutzer (offene Studie)",
    ]
    by_holder_descending = _holders_and_roles(
        _study_access_rows(instance, order_by="holder_label", order_desc=True)
    )
    assert [holder for holder, _ in by_holder_descending] == sorted(
        (holder for holder, _ in by_holder_descending), reverse=True
    )
    # Only one row expires: rows without an end come after it, as PostgreSQL sorts NULL.
    by_expiry = _study_access_rows(instance, order_by="expires_at", limit=1)
    assert by_expiry["items"][0]["holder_label"] == "holder-d"
    assert by_expiry["total_count"] == 7


@pytest.mark.parametrize("order_by", ["user", "email", "holder_label; DROP TABLE study"])
def test_study_access_list_can_only_be_sorted_by_fields_of_its_rows(
    isolated_db, monkeypatch, order_by
):
    instance = _instance_with_study_grants(monkeypatch)
    response = instance.as_user("admin").get(
        f"/api/study/{instance.study_id}/access", params={"order_by": order_by}
    )
    assert response.status_code == 422, response.text
