from typing import List, Dict
import json
import uuid

from utils import (
    req,
    dict_must_contain,
    create_test_study,
    TestDataContainerStudy,
    create_test_user,
    authorize_for_access_token,
    dictyfy,
)


def test_endpoint_study_list():
    """Test GET /api/study endpoint"""
    # Create multiple studies
    study1 = create_test_study(study_name="TestListStudy1", with_events=1)
    study2 = create_test_study(study_name="TestListStudy2", with_events=1)

    # List all studies
    response = req("api/study", method="get")

    dict_must_contain(
        response,
        required_keys=["total_count", "offset", "count", "items"],
        exception_dict_identifier="list studies response",
    )

    # Should contain at least our two test studies
    assert response["count"] >= 2

    # Verify study objects
    for study in response["items"]:
        dict_must_contain(
            study,
            required_keys=[
                "id",
                "display_name",
                "created_at",
                "deactivated",
                # Issue #344: every study reports whether its permissions come from an
                # OIDC group mapping, so the client can hide the permission controls and
                # warn before a rename (the mapping is keyed by the display name).
                "is_oidc_permission_managed",
                "oidc_managed_permissions",
            ],
            exception_dict_identifier="study item",
        )


def test_endpoint_study_create():
    """Test POST /api/study endpoint"""

    from medlogserver.model.study import StudyCreateAPI, Study
    from medlogserver.api.routes.routes_study import create_study

    study_name = "test_endpoint_study_create"
    study_data = StudyCreateAPI(display_name=study_name)
    study_response = req(
        "api/study",
        method="post",
        b=dictyfy(study_data),
    )
    print("study_response", study_response)

    dict_must_contain(
        study_response,
        required_keys=["id", "created_at"],
        required_keys_and_val={
            "deactivated": False,
            "display_name": study_name,
            "no_permissions": False,
        },
        exception_dict_identifier="create study response",
    )

    # Test duplicate study name
    req(
        "api/study",
        method="post",
        b=dictyfy(study_data),
        expected_http_code=409,
    )


def test_endpoint_study_update():
    """Test PATCH /api/study/{study_id} endpoint"""
    study_data = create_test_study(study_name="TestUpdateStudy", with_events=0)

    update_data = {
        "display_name": "Updated Study Name",
    }

    # Update study
    updated_study = req(
        f"api/study/{study_data.study.id}", method="patch", b=update_data
    )

    dict_must_contain(
        updated_study,
        required_keys=["id", "created_at"],
        required_keys_and_val={
            "deactivated": False,
            "display_name": "Updated Study Name",
            "no_permissions": False,
        },
        exception_dict_identifier="update study",
    )


def test_endpoint_study_delete():
    """Test DELETE /api/study/{study_id} endpoint"""
    study_data = create_test_study(study_name="TestDeleteStudy", with_events=0)

    # Try to delete study (should return 501 Not Implemented)
    req(
        f"api/study/{study_data.study.id}",
        method="delete",
        expected_http_code=501,
    )


def test_create_duplicate_study_name():
    from medlogserver.model.study import StudyCreateAPI, Study, StudyUpdate
    from medlogserver.api.routes.routes_study import create_study

    study_name = "test_create_duplicate_study_name"
    study_data = StudyCreateAPI(display_name=study_name)
    study_response = req(
        "api/study",
        method="post",
        b=dictyfy(study_data),
    )
    print("study_response", study_response)

    # Try duplicate study name
    req(
        "api/study",
        method="post",
        b=dictyfy(study_data),
        expected_http_code=409,
    )

    # create new study with temp
    new_study_with_temp_name = req(
        "api/study",
        method="post",
        b=dictyfy(StudyCreateAPI(display_name=f"{study_name}_tmp")),
    )

    # Try Update study with themp name to dupplicate name
    updated_study = req(
        f"api/study/{new_study_with_temp_name['id']}",
        method="patch",
        b=dictyfy(StudyUpdate(display_name=study_name)),
        expected_http_code=409,
    )


def test_endpoint_study_create_without_name_issue_177():
    """A study can not be created without a name, nor have its name removed later."""
    for body in [{}, {"display_name": None}, {"display_name": ""}, {"display_name": "   "}]:
        req("api/study", method="post", b=body, expected_http_code=422)

    study = req(
        "api/study",
        method="post",
        b={"display_name": "  test_study_name_issue_177  "},
    )
    assert study["display_name"] == "test_study_name_issue_177"

    for body in [{"display_name": None}, {"display_name": ""}, {"display_name": "   "}]:
        req(
            f"api/study/{study['id']}",
            method="patch",
            b=body,
            expected_http_code=422,
        )

    # A PATCH that does not touch the name keeps it.
    updated = req(
        f"api/study/{study['id']}",
        method="patch",
        b={"proband_external_id_example": "AAA1111"},
    )
    assert updated["display_name"] == "test_study_name_issue_177"


def test_endpoint_study_issue_190():
    """Test DELETE /api/study/{study_id}/permissions/{user_id} endpoint"""
    study_data = create_test_study(study_name="TestIssue190", with_events=1)

    # Create a test user ID (you would normally get this from a real user)
    test_user = create_test_user(
        user_name="user_test_endpoint_study_issue_190",
        password="we4r03rredf8",
        email="f@f2.de",
    )
    test_user_access_token = authorize_for_access_token(
        username=test_user.user_name,
        pw="we4r03rredf8",
        set_as_global_default_login=False,
    )

    study_list = req("api/study", method="get", access_token=test_user_access_token)
    dict_must_contain(
        study_list,
        required_keys_and_val={"total_count": 0, "offset": 0, "count": 0, "items": []},
        exception_dict_identifier="test_endpoint_study_issue_190",
    )


def test_endpoint_study_clone():
    """Test POST /api/study/{study_id}/clone endpoint (issue #330)

    A clone must carry over the complete study setup (proband ID config + event
    structure) but none of the collected data.
    """
    source = create_test_study(study_name="TestCloneSource", with_events=3)

    # give the source study a full proband-ID configuration, so we can verify that all
    # of it is carried over to the clone
    proband_id_config = {
        "proband_external_id_pattern": "^[A-Z]{3}[0-9]{4}$",
        "proband_external_id_pattern_error_text": "3 Großbuchstaben, dann 4 Ziffern",
        "proband_external_id_normalization": "uppercase",
        "proband_external_id_example": "AAA1111",
        "no_permissions": True,
    }
    req(f"api/study/{source.study.id}", method="patch", b=proband_id_config)

    clone = req(
        f"api/study/{source.study.id}/clone",
        method="post",
        b={"display_name": "TestCloneTarget"},
    )

    dict_must_contain(
        clone,
        required_keys=["id", "created_at"],
        required_keys_and_val={
            "display_name": "TestCloneTarget",
            "deactivated": False,
            **proband_id_config,
        },
        exception_dict_identifier="clone study response",
    )
    # a clone is a *new* study, not an alias of the source
    assert clone["id"] != str(source.study.id)

    # event structure is copied 1:1 (name + order_position), with fresh event ids
    source_events = req(f"api/study/{source.study.id}/event", method="get")["items"]
    clone_events = req(f"api/study/{clone['id']}/event", method="get")["items"]
    assert len(clone_events) == len(source_events) == 3
    assert [(e["name"], e["order_position"]) for e in clone_events] == [
        (e["name"], e["order_position"]) for e in source_events
    ]
    assert set(e["id"] for e in clone_events).isdisjoint(
        set(e["id"] for e in source_events)
    )
    for event in clone_events:
        assert event["study_id"] == clone["id"]

    # An open study gives every user data rights: do not leave them open for later tests.
    for study_id in (source.study.id, clone["id"]):
        req(f"api/study/{study_id}", method="patch", b={"no_permissions": False})


def test_endpoint_study_clone_does_not_copy_collected_data():
    """A clone starts empty: interviews/intakes of the source are not copied."""
    source = create_test_study(
        study_name="TestCloneNoData",
        with_events=2,
        with_interviews_per_event_per_proband=1,
        proband_count=2,
    )
    source_interviews = req(f"api/study/{source.study.id}/interview", method="get")
    assert len(source_interviews) > 0

    clone = req(
        f"api/study/{source.study.id}/clone",
        method="post",
        b={"display_name": "TestCloneNoDataTarget"},
    )
    clone_interviews = req(f"api/study/{clone['id']}/interview", method="get")
    assert clone_interviews == []


def test_endpoint_study_clone_duplicate_name():
    """Cloning to an already taken study name is rejected with 409."""
    source = create_test_study(study_name="TestCloneDuplicateSource", with_events=1)
    create_test_study(study_name="TestCloneDuplicateExisting", with_events=0)

    req(
        f"api/study/{source.study.id}/clone",
        method="post",
        b={"display_name": "TestCloneDuplicateExisting"},
        expected_http_code=409,
    )

    # the failed clone must not have left anything behind
    all_study_names = [
        s["display_name"] for s in req("api/study", method="get", q={"limit": 1000})["items"]
    ]
    assert all_study_names.count("TestCloneDuplicateExisting") == 1


def test_endpoint_study_clone_unknown_source():
    """Cloning a non existing study is rejected with 404."""
    req(
        f"api/study/{uuid.uuid4()}/clone",
        method="post",
        b={"display_name": "TestCloneUnknownSource"},
        expected_http_code=404,
    )


def test_endpoint_study_clone_empty_name():
    """An empty/whitespace only study name is rejected by validation."""
    source = create_test_study(study_name="TestCloneEmptyName", with_events=0)
    req(
        f"api/study/{source.study.id}/clone",
        method="post",
        b={"display_name": "   "},
        expected_http_code=422,
    )


def test_cloning_needs_study_view_on_the_source_and_study_create():
    """A source the caller can not see answers 404 like a missing study. Seeing it is not
    enough: cloning creates a study and needs `study.create`."""
    source = create_test_study(study_name="TestCloneNoAdmin", with_events=1)
    test_user = create_test_user(
        user_name="user_test_endpoint_study_clone",
        password="we4r03rredf8",
        email="clone_test_user@test.de",
    )
    test_user_access_token = authorize_for_access_token(
        username=test_user.user_name,
        pw="we4r03rredf8",
        set_as_global_default_login=False,
    )
    req(
        f"api/study/{source.study.id}/clone",
        method="post",
        b={"display_name": "TestCloneNoAdminTarget"},
        access_token=test_user_access_token,
        expected_http_code=404,
    )
    req(
        f"api/study/{source.study.id}/permissions/{test_user.id}",
        method="put",
        b={"is_study_admin": True},
    )
    refusal = req(
        f"api/study/{source.study.id}/clone",
        method="post",
        b={"display_name": "TestCloneNoAdminTarget"},
        access_token=test_user_access_token,
        expected_http_code=403,
    )
    assert refusal["reason"] == "missing_capability"
    assert refusal["missing_capability"] == "study.create"


def test_endpoint_study_clone_deactivated_source():
    """A deactivated study stays usable as a template - the clone is created active."""
    source = create_test_study(study_name="TestCloneDeactivated", with_events=2)
    req(
        f"api/study/{source.study.id}",
        method="patch",
        b={"deactivated": True},
    )

    clone = req(
        f"api/study/{source.study.id}/clone",
        method="post",
        b={"display_name": "TestCloneDeactivatedTarget"},
    )
    assert clone["deactivated"] is False
    clone_events = req(f"api/study/{clone['id']}/event", method="get")["items"]
    assert len(clone_events) == 2


def test_deactivated_study_stays_readable_but_closed_for_data_entry():
    """Issue #348: a deactivated study must not vanish from the per-study endpoints.

    Before the fix `UserStudyAccessCollection.init()` resolved a single study without
    `show_deactivated=True`, so every endpoint behind `user_has_study_access` answered
    404 "study does not exist" for a deactivated study - including
    `/study/{id}/permissions/me`, which broke the frontend bootstrap for admins.

    A deactivated study is now readable and administrable, but closed for data
    collection: the interviewer role is denied, so no interviews/intakes can be created.
    """
    study_data = create_test_study(
        study_name="TestDeactivatedStudyAccess", with_events=1
    )
    study_id = str(study_data.study.id)
    event_id = str(study_data.events[0].event.id)

    req(f"api/study/{study_id}", method="patch", b={"deactivated": True})

    # Readable: events of a deactivated study can still be listed
    events = req(f"api/study/{study_id}/event", method="get")
    assert len(events["items"]) == 1

    # Closed for data entry: no new interviews, not even for an instance admin
    req(
        f"api/study/{study_id}/event/{event_id}/interview",
        method="post",
        b={"proband_external_id": "deact-proband-1", "proband_has_taken_meds": True},
        expected_http_code=403,
    )

    # Administrable: the study can be reactivated again (impossible while it 404ed)
    reactivated = req(
        f"api/study/{study_id}", method="patch", b={"deactivated": False}
    )
    assert reactivated["deactivated"] is False

    # ... and data entry works again afterwards
    interview = req(
        f"api/study/{study_id}/event/{event_id}/interview",
        method="post",
        b={"proband_external_id": "deact-proband-1", "proband_has_taken_meds": True},
    )
    assert interview["proband_external_id"] == "deact-proband-1"


def test_deactivated_study_permissions_me_for_study_member():
    """A user with a study permission row can still read /permissions/me after deactivation.

    The synthetic-permission branches for admins/usermanagers are covered in
    tests_study_permission.py; this checks the plain DB-row path (issue #348).
    """
    study_data = create_test_study(
        study_name="TestDeactivatedStudyMemberPerms", with_events=0
    )
    study_id = str(study_data.study.id)
    user_password = "deact_member_pw_7731"
    member = create_test_user(
        user_name="deactivated_study_member",
        password=user_password,
        email="deactivated_study_member@test.com",
    )
    req(
        f"api/study/{study_id}/permissions/{member.id}",
        method="put",
        b={"is_study_viewer": True, "is_study_interviewer": True},
    )
    member_token = authorize_for_access_token(
        username=member.user_name,
        pw=user_password,
        set_as_global_default_login=False,
    )

    req(f"api/study/{study_id}", method="patch", b={"deactivated": True})

    result = req(
        f"api/study/{study_id}/permissions/me",
        method="get",
        access_token=member_token,
    )
    assert result["study_id"] == study_id
    assert result["user_id"] == str(member.id)
    assert result["is_study_viewer"] is True


def test_endpoint_study_oidc_signal_for_an_unmapped_study():
    """A study that no STUDY_PERMISSION_MAPPING references reports the empty signal.

    Issue #344. Studies created by the test suite are not part of the OIDC mapping, so
    both fields must stay at their "nothing is OIDC-managed here" values on create,
    update and list. The mapped counterpart is covered in tests_oidc_mapping.py, since
    that study only exists after an OIDC login.
    """
    from medlogserver.model.study import StudyCreateAPI

    study_name = "test_study_oidc_signal_unmapped"
    created = req(
        "api/study",
        method="post",
        b=dictyfy(StudyCreateAPI(display_name=study_name)),
    )
    dict_must_contain(
        created,
        required_keys_and_val={
            "is_oidc_permission_managed": False,
            "oidc_managed_permissions": [],
        },
        exception_dict_identifier="create study response",
    )

    updated = req(
        f"api/study/{created['id']}",
        method="patch",
        b={"display_name": f"{study_name}_renamed"},
    )
    dict_must_contain(
        updated,
        required_keys_and_val={
            "is_oidc_permission_managed": False,
            "oidc_managed_permissions": [],
        },
        exception_dict_identifier="update study response",
    )

    # A high limit: the suite creates well over a page worth of studies before this
    # test runs, and the study just created would otherwise not be on the first page.
    listed = req("api/study", method="get", q={"limit": 10000})
    study = next(
        (s for s in listed["items"] if s["id"] == created["id"]),
        None,
    )
    assert study is not None, f"Study '{study_name}' not found in the study listing"
    dict_must_contain(
        study,
        required_keys_and_val={
            "is_oidc_permission_managed": False,
            "oidc_managed_permissions": [],
        },
        exception_dict_identifier="listed study",
    )


def test_endpoint_study_list_pagination():
    """`limit` is a page size: a second page must not come back empty."""
    create_test_study(study_name="TestListPaginationStudy1", with_events=0)
    create_test_study(study_name="TestListPaginationStudy2", with_events=0)

    all_studies = req("api/study", method="get", q={"limit": 10000})
    assert all_studies["total_count"] >= 2
    all_ids = [s["id"] for s in all_studies["items"]]

    second_page = req("api/study", method="get", q={"offset": 1, "limit": 1})
    assert second_page["count"] == 1
    assert second_page["total_count"] == all_studies["total_count"]
    assert [s["id"] for s in second_page["items"]] == all_ids[1:2]
