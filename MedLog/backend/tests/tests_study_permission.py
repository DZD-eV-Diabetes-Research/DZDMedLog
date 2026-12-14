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
from statics import ADMIN_USER_NAME, ADMIN_USER_PW


def test_endpoint_study_permissions_list():
    """Test GET /api/study/{study_id}/permissions endpoint"""
    study_data = create_test_study(study_name="TestListPermissionsStudy", with_events=0)

    # List permissions
    response = req(f"api/study/{study_data.study.id}/permissions", method="get")

    dict_must_contain(
        response,
        required_keys=["total_count", "offset", "count", "items"],
        exception_dict_identifier="list permissions response",
    )

    # Verify permission objects
    for permission in response["items"]:
        dict_must_contain(
            permission,
            required_keys=[
                "id",
                "user_id",
                "study_id",
                "is_study_admin",
                "is_interviewer",
                "created_at",
            ],
            exception_dict_identifier="permission item",
        )


def test_endpoint_study_permissions_get():
    """Test GET /api/study/{study_id}/permissions/{user_id} endpoint"""
    study_data = create_test_study(study_name="TestGetPermissionStudy", with_events=3)
    user_password = "we9gij2409rv"
    test_user = create_test_user(
        user_name="permtestuser", password=user_password, email="ptest@test.com"
    )
    test_user_access_token = authorize_for_access_token(
        username=test_user.user_name,
        pw=user_password,
        set_as_global_default_login=False,
    )

    from medlogserver.api.routes.routes_event import list_events

    # Step1 new test user should not see the study as the account has not permission

    res = req(
        f"/api/study/{study_data.study.id}/event",
        method="get",
        access_token=test_user_access_token,
        tolerated_error_codes=[404],
    )
    assert "does not exist" in res["detail"]
    print("res", res)

    # Step 2: create persmission with admin
    from medlogserver.api.routes.routes_study_permission import (
        create_or_update_permission,
    )
    from medlogserver.model.study_permission import StudyPermissonUpdate

    view_perm = StudyPermissonUpdate(is_study_viewer=1)
    result_permission = req(
        f"/api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="put",
        b=dictyfy(view_perm),
    )
    print("result_permission", result_permission)
    dict_must_contain(
        d=result_permission,
        required_keys_and_val={
            "is_study_interviewer": False,
            "is_study_admin": False,
            "is_study_viewer": True,
        },
    )
    permission_get = req(
        f"/api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="get",
    )
    print("result_permission", result_permission)
    print("permission_get", permission_get)

    assert result_permission == permission_get

    events = req(
        f"/api/study/{study_data.study.id}/event",
        method="get",
        access_token=test_user_access_token,
    )
    print("events", events)

    assert len(events["items"]) == 3
    # step 3: we still should not be allowed to create an interview
    from medlogserver.model.interview import InterviewCreateAPI

    interview_create = InterviewCreateAPI(
        proband_external_id="4356", proband_has_taken_meds=True
    )
    res = req(
        f"/api/study/{study_data.study.id}/event/{study_data.events[0].event.id}/interview",
        method="post",
        b=dictyfy(interview_create),
        access_token=test_user_access_token,
        tolerated_error_codes=[403],
    )
    assert res["reason"] == "missing_capability", res
    assert res["missing_capability"] == "data.write", res

    # step 4: give inetrview permissions
    view_perm = StudyPermissonUpdate(is_study_interviewer=1)
    result_permission = req(
        f"/api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="put",
        b=dictyfy(view_perm),
    )
    dict_must_contain(
        d=result_permission,
        required_keys_and_val={
            "is_study_interviewer": True,
            "is_study_admin": False,
            "is_study_viewer": True,
        },
    )


def test_endpoint_study_permissions_create_or_update():
    """Test PUT /api/study/{study_id}/permissions/{user_id} endpoint"""
    study_data = create_test_study(
        study_name="TestCreatePermissionStudy", with_events=0
    )

    # Create a test user ID (you would normally get this from a real user)
    test_user_id = create_test_user(
        user_name="user_test_endpoint_study_permissions_create_or_update",
        password="we4r03rredf8",
        email="f@f.de",
    )

    # Create permission data
    permission_data = {"is_study_admin": True, "is_study_interviewer": True}

    # Create new permission
    new_permission = req(
        f"api/study/{study_data.study.id}/permissions/{test_user_id.id}",
        method="put",
        b=permission_data,
    )

    dict_must_contain(
        new_permission,
        required_keys_and_val={"is_study_admin": True, "is_study_interviewer": True},
        exception_dict_identifier="create permission response",
    )

    # Update permission
    update_data = {"is_study_admin": False, "is_study_interviewer": True}

    # Update existing permission
    updated_permission = req(
        f"api/study/{study_data.study.id}/permissions/{test_user_id.id}",
        method="put",
        b=update_data,
    )

    dict_must_contain(
        updated_permission,
        required_keys_and_val={"is_study_admin": False, "is_study_interviewer": True},
        exception_dict_identifier="create permission response",
    )


def test_endpoint_study_permissions_delete():
    """Test DELETE /api/study/{study_id}/permissions/{user_id} endpoint"""
    study_data = create_test_study(
        study_name="TestDeletePermissionStudy", with_events=1
    )

    # Create a test user ID (you would normally get this from a real user)
    test_user = create_test_user(
        user_name="user_test_endpoint_study_permissions_delete",
        password="we4r03rredf8",
        email="f@f2.de",
    )
    test_user_access_token = authorize_for_access_token(
        username=test_user.user_name,
        pw="we4r03rredf8",
        set_as_global_default_login=False,
    )

    # Create permission data
    permission_data = {"is_study_admin": True, "is_study_interviewer": True}

    # Create new permission
    new_permission = req(
        f"api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="put",
        b=permission_data,
    )

    dict_must_contain(
        new_permission,
        required_keys_and_val={"is_study_admin": True, "is_study_interviewer": True},
        exception_dict_identifier="create permission response",
    )

    events = req(
        f"/api/study/{study_data.study.id}/event",
        method="get",
        access_token=test_user_access_token,
    )
    # user is now alloweed to see events
    print("events", events)
    assert len(events["items"]) == 1

    # Delete existing permission
    delete_response = req(
        f"api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="delete",
        expected_http_code=204,
    )

    # Test if permission is not existent now
    req(
        f"api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="get",
        expected_http_code=404,
    )
    # user should now not see the study at all
    events = req(
        f"/api/study/{study_data.study.id}/event",
        method="get",
        access_token=test_user_access_token,
        expected_http_code=404,
    )


def test_full_permission_workflow():

    study_data = create_test_study(
        study_name="TestStudyPermissionFullWorkflow", with_events=3
    )
    user_password = "we9gij2409rv"
    test_user = create_test_user(
        user_name="user_test_full_permission_workflow",
        password=user_password,
        email="pwftest@test.com",
    )
    test_user_access_token = authorize_for_access_token(
        username=test_user.user_name,
        pw=user_password,
        set_as_global_default_login=False,
    )

    from medlogserver.api.routes.routes_event import list_events

    # Step1 new test user should not see the study as the account has not permission

    res = req(
        f"/api/study/{study_data.study.id}/event",
        method="get",
        access_token=test_user_access_token,
        tolerated_error_codes=[404],
    )
    assert "does not exist" in res["detail"]
    print("res", res)

    # Step 2: create persmission with admin
    from medlogserver.api.routes.routes_study_permission import (
        create_or_update_permission,
    )
    from medlogserver.model.study_permission import StudyPermissonUpdate

    view_perm = StudyPermissonUpdate(is_study_viewer=1)
    result_permission = req(
        f"/api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="put",
        b=dictyfy(view_perm),
    )
    print("result_permission", result_permission)
    dict_must_contain(
        result_permission,
        required_keys_and_val={
            "is_study_interviewer": False,
            "is_study_admin": False,
            "is_study_viewer": True,
        },
        exception_dict_identifier="create permission response",
    )

    events = req(
        f"/api/study/{study_data.study.id}/event",
        method="get",
        access_token=test_user_access_token,
    )
    print("events", events)

    assert len(events["items"]) == 3
    # step 3: we still should not be allowed to create an interview
    from medlogserver.model.interview import InterviewCreateAPI

    interview_create = InterviewCreateAPI(
        proband_external_id="4356", proband_has_taken_meds=True
    )
    res = req(
        f"/api/study/{study_data.study.id}/event/{study_data.events[0].event.id}/interview",
        method="post",
        b=dictyfy(interview_create),
        access_token=test_user_access_token,
        tolerated_error_codes=[403],
    )
    assert res["reason"] == "missing_capability", res
    assert res["missing_capability"] == "data.write", res

    # step 4: give inetrview permissions
    view_perm = StudyPermissonUpdate(is_study_interviewer=1)
    result_permission = req(
        f"/api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="put",
        b=dictyfy(view_perm),
    )
    dict_must_contain(
        result_permission,
        required_keys_and_val={
            "is_study_interviewer": True,
            "is_study_admin": False,
            "is_study_viewer": True,
        },
        exception_dict_identifier="create permission response",
    )

    from medlogserver.api.routes.routes_interview import create_interview

    created_interview = req(
        f"/api/study/{study_data.study.id}/event/{study_data.events[0].event.id}/interview",
        method="post",
        b=dictyfy(interview_create),
        access_token=test_user_access_token,
    )
    print("created_interview", created_interview)
    dict_must_contain(
        created_interview,
        required_keys=["interview_start_time_utc"],
        required_keys_and_val={"proband_external_id": "4356"},
    )

    # step 5: user is still not allowed to create a new event
    from medlogserver.model.event import EventCreateAPI, EventRead
    from medlogserver.api.routes.routes_event import create_event

    event = EventCreateAPI(name=f"EventTestPerm", order_position=99)

    res = req(
        f"api/study/{study_data.study.id}/event",
        method="post",
        b=dictyfy(event),
        access_token=test_user_access_token,
        tolerated_error_codes=[403],
    )
    print("res", res)
    assert res["reason"] == "missing_capability"
    assert res["missing_capability"] == "study.configure"

    # step 6: Give user study adminrights
    view_perm = StudyPermissonUpdate(is_study_admin=1)
    result_permission = req(
        f"/api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="put",
        b=dictyfy(view_perm),
    )
    print("result_permission", result_permission)
    dict_must_contain(
        result_permission,
        required_keys_and_val={
            "is_study_interviewer": True,
            "is_study_admin": True,
            "is_study_viewer": True,
        },
        exception_dict_identifier="create permission response",
    )

    res = req(
        f"api/study/{study_data.study.id}/event",
        method="post",
        b=dictyfy(event),
        access_token=test_user_access_token,
    )
    print("res", res)
    events = req(
        f"/api/study/{study_data.study.id}/event",
        method="get",
        access_token=test_user_access_token,
    )
    print("events", events)

    # we now should have 4 events
    assert len(events["items"]) == 4


def test_endpoint_study_permissions_me_as_admin_without_db_row():
    """Admin user with no explicit DB permission row must get a synthetic all-true permission."""
    study_data = create_test_study(
        study_name="TestAdminPermsMeNoDBRow", with_events=0
    )
    # The default req() uses the admin token; admin has no DB row for this fresh study.
    result = req(
        f"/api/study/{study_data.study.id}/permissions/me",
        method="get",
    )
    dict_must_contain(
        result,
        required_keys_and_val={
            "is_study_viewer": True,
            "is_study_interviewer": True,
            "is_study_admin": True,
        },
        exception_dict_identifier="admin synthetic permission",
    )
    assert result["user_id"] is not None
    assert result["study_id"] == str(study_data.study.id)


def test_admin_can_not_change_own_study_permissions_and_keeps_full_rights():
    """Nobody changes their own rights, an admin neither. `/permissions/me` reports the
    effective rights, so it shows the admin's full access."""
    study_data = create_test_study(
        study_name="TestAdminPermsMeWithDBRow", with_events=0
    )
    admin_id = req("/api/user/me", method="get")["id"]

    from medlogserver.model.study_permission import StudyPermissonUpdate

    restricted_perm = StudyPermissonUpdate(
        is_study_viewer=True, is_study_interviewer=False, is_study_admin=False
    )
    refusal = req(
        f"/api/study/{study_data.study.id}/permissions/{admin_id}",
        method="put",
        b=dictyfy(restricted_perm),
        expected_http_code=403,
    )
    assert refusal["reason"] == "self_action"

    result = req(
        f"/api/study/{study_data.study.id}/permissions/me",
        method="get",
    )
    dict_must_contain(
        result,
        required_keys_and_val={
            "is_study_viewer": True,
            "is_study_interviewer": True,
            "is_study_admin": True,
        },
        exception_dict_identifier="admin effective permission",
    )
    assert result["user_id"] == admin_id


def test_endpoint_study_permissions_me_as_regular_user():
    """Regular user with an explicit study permission gets their actual permission record."""
    study_data = create_test_study(
        study_name="TestRegularUserPermsMe", with_events=0
    )
    user_password = "reguser_pw_9301"
    test_user = create_test_user(
        user_name="perms_me_regular_user",
        password=user_password,
        email="perms_me_regular@test.com",
    )
    test_user_token = authorize_for_access_token(
        username=test_user.user_name,
        pw=user_password,
        set_as_global_default_login=False,
    )

    from medlogserver.model.study_permission import StudyPermissonUpdate

    # Grant viewer + interviewer, not admin
    perm = StudyPermissonUpdate(
        is_study_viewer=True, is_study_interviewer=True, is_study_admin=False
    )
    req(
        f"/api/study/{study_data.study.id}/permissions/{test_user.id}",
        method="put",
        b=dictyfy(perm),
    )

    result = req(
        f"/api/study/{study_data.study.id}/permissions/me",
        method="get",
        access_token=test_user_token,
    )
    dict_must_contain(
        result,
        required_keys_and_val={
            "is_study_viewer": True,
            "is_study_interviewer": True,
            "is_study_admin": False,
        },
        exception_dict_identifier="regular user permission /me",
    )
    assert result["user_id"] == str(test_user.id)


def test_endpoint_study_permissions_me_as_usermanager_without_db_row():
    """Usermanager with no explicit DB permission row gets an all-false synthetic permission.

    A usermanager may list every study to manage its permissions, but that is not a
    study-level role: /permissions/me must not report them as a viewer of the study.
    """
    from medlogserver.config import Config as _Config

    _config = _Config()
    study_data = create_test_study(
        study_name="TestUsermanagerPermsMeNoDBRow", with_events=0
    )
    user_password = "umgr_pw_4821"
    um_user = create_test_user(
        user_name="perms_me_usermanager",
        password=user_password,
        email="perms_me_usermanager@test.com",
    )
    # Elevate to usermanager role (no admin)
    req(
        f"/api/user/{um_user.id}",
        method="patch",
        b={"roles": [_config.USERMANAGER_ROLE_NAME]},
    )
    um_token = authorize_for_access_token(
        username=um_user.user_name,
        pw=user_password,
        set_as_global_default_login=False,
    )

    result = req(
        f"/api/study/{study_data.study.id}/permissions/me",
        method="get",
        access_token=um_token,
    )
    # The usermanager role grants no study-level permission of its own
    dict_must_contain(
        result,
        required_keys_and_val={
            "is_study_viewer": False,
            "is_study_interviewer": False,
            "is_study_admin": False,
        },
        exception_dict_identifier="usermanager synthetic permission",
    )
    assert result["user_id"] == str(um_user.id)
    assert result["study_id"] == str(study_data.study.id)


def test_endpoint_study_permissions_me_as_usermanager_with_explicit_db_row():
    """Usermanager who also has an explicit DB permission row gets that row back."""
    from medlogserver.config import Config as _Config
    from medlogserver.model.study_permission import StudyPermissonUpdate

    _config = _Config()
    study_data = create_test_study(
        study_name="TestUsermanagerPermsMeWithDBRow", with_events=0
    )
    user_password = "umgr_pw_2954"
    um_user = create_test_user(
        user_name="perms_me_usermanager_dbrow",
        password=user_password,
        email="perms_me_usermanager_dbrow@test.com",
    )
    req(
        f"/api/user/{um_user.id}",
        method="patch",
        b={"roles": [_config.USERMANAGER_ROLE_NAME]},
    )
    um_token = authorize_for_access_token(
        username=um_user.user_name,
        pw=user_password,
        set_as_global_default_login=False,
    )

    # Give an explicit interviewer permission via admin
    explicit_perm = StudyPermissonUpdate(is_study_interviewer=True)
    req(
        f"/api/study/{study_data.study.id}/permissions/{um_user.id}",
        method="put",
        b=dictyfy(explicit_perm),
    )

    result = req(
        f"/api/study/{study_data.study.id}/permissions/me",
        method="get",
        access_token=um_token,
    )
    # Should return the DB row, not the synthetic viewer-only one
    dict_must_contain(
        result,
        required_keys_and_val={
            "is_study_viewer": True,
            "is_study_interviewer": True,
        },
        exception_dict_identifier="usermanager explicit permission",
    )
    assert result["user_id"] == str(um_user.id)


def test_endpoint_study_permissions_delete_nonexistent_returns_404():
    """Deleting a permission that does not exist must return 404, not crash."""
    study_data = create_test_study(
        study_name="TestDeleteNonexistentPermission", with_events=0
    )
    # Create a user but give them no study permission
    no_perm_user = create_test_user(
        user_name="delete_perm_no_perm_user",
        password="delperm_pw_7731",
        email="delete_perm_noperm@test.com",
    )
    req(
        f"/api/study/{study_data.study.id}/permissions/{no_perm_user.id}",
        method="delete",
        expected_http_code=404,
    )


def test_study_admin_can_manage_permissions_in_own_study():
    """A user with is_study_admin on a study can grant and read permissions for
    other users within that same study, without holding any global role.
    """
    study_data = create_test_study(
        study_name="TestStudyAdminManagesOwnStudy", with_events=0
    )
    study_id = study_data.study.id

    # Create the study admin user
    study_admin_pw = "studyadmin_pw_1847"
    study_admin = create_test_user(
        user_name="study_admin_own_study",
        password=study_admin_pw,
        email="study_admin_own@test.com",
    )
    req(
        f"/api/study/{study_id}/permissions/{study_admin.id}",
        method="put",
        b={"is_study_admin": True},
    )
    study_admin_token = authorize_for_access_token(
        username=study_admin.user_name,
        pw=study_admin_pw,
        set_as_global_default_login=False,
    )

    # Create a second user who has no permissions yet
    target_user = create_test_user(
        user_name="study_admin_target_user",
        password="target_pw_9923",
        email="study_admin_target@test.com",
    )

    # Study admin grants the target user viewer access — must succeed
    result = req(
        f"/api/study/{study_id}/permissions/{target_user.id}",
        method="put",
        b={"is_study_viewer": True},
        access_token=study_admin_token,
    )
    dict_must_contain(
        result,
        required_keys_and_val={"is_study_viewer": True},
        exception_dict_identifier="study admin granted permission",
    )

    # Study admin can also read the permissions list for their study
    perm_list = req(
        f"/api/study/{study_id}/permissions",
        method="get",
        access_token=study_admin_token,
    )
    assert perm_list["total_count"] >= 2, (
        f"Expected at least 2 permission records (admin + target), got: {perm_list}"
    )
    print("  ✓ Study admin successfully managed permissions in own study")


def test_study_admin_cannot_manage_permissions_in_other_study():
    """A user with is_study_admin on study A must be denied access to the
    permission management endpoints of study B.
    """
    study_a = create_test_study(
        study_name="TestStudyAdminBoundaryStudyA", with_events=0
    )
    study_b = create_test_study(
        study_name="TestStudyAdminBoundaryStudyB", with_events=0
    )

    # Create user with study admin rights on study A only
    admin_pw = "studyadmin_boundary_pw_3321"
    study_a_admin = create_test_user(
        user_name="study_admin_boundary_user",
        password=admin_pw,
        email="study_admin_boundary@test.com",
    )
    req(
        f"/api/study/{study_a.study.id}/permissions/{study_a_admin.id}",
        method="put",
        b={"is_study_admin": True},
    )
    admin_token = authorize_for_access_token(
        username=study_a_admin.user_name,
        pw=admin_pw,
        set_as_global_default_login=False,
    )

    # Create a target user to try to grant permissions to in study B
    target_user = create_test_user(
        user_name="study_admin_boundary_target",
        password="boundary_target_pw_5512",
        email="study_admin_boundary_target@test.com",
    )

    # Study A admin tries to grant permissions in study B — must be denied.
    # The response is 404 (not 403) because the access layer does not reveal
    # that the study exists to a user who has no access to it at all.
    req(
        f"/api/study/{study_b.study.id}/permissions/{target_user.id}",
        method="put",
        b={"is_study_viewer": True},
        access_token=admin_token,
        expected_http_code=404,
    )

    # Same for reading the permissions list of study B
    req(
        f"/api/study/{study_b.study.id}/permissions",
        method="get",
        access_token=admin_token,
        expected_http_code=404,
    )
    print("  ✓ Study admin correctly blocked from managing permissions in a different study")


def test_endpoint_study_permissions_me_as_admin_on_deactivated_study():
    """Issue #348: a global admin must be able to read /permissions/me for a deactivated study.

    The frontend bootstrap lists all studies (including deactivated ones) and then asks
    for the caller's permissions per study. `UserStudyAccessCollection.init()` resolves a
    single study via `StudyCRUD.get()` without `show_deactivated=True`, so for a
    deactivated study no access entry is built and `user_has_study_access` answers
    404 "Study ... does not exist" - the bootstrap error in the issue.
    """
    study_data = create_test_study(
        study_name="TestAdminPermsMeDeactivatedStudy", with_events=0
    )
    study_id = str(study_data.study.id)

    # Deactivate the study (as admin, while it is still active and thus reachable)
    deactivated_study = req(
        f"/api/study/{study_id}",
        method="patch",
        b={"deactivated": True},
    )
    assert deactivated_study["deactivated"] is True

    # The bootstrap lists deactivated studies too, so the frontend knows this study id
    # (a generous limit: the test suite leaves more than one page of studies behind)
    studies = req(
        "/api/study", method="get", q={"show_deactived": True, "limit": 10000}
    )
    assert study_id in [
        s["id"] for s in studies["items"]
    ], "deactivated study is not listed for an admin - test setup is wrong"

    # ... and then asks for its own permissions for every listed study. This is the
    # call that currently fails with 404.
    result = req(
        f"/api/study/{study_id}/permissions/me",
        method="get",
    )
    dict_must_contain(
        result,
        required_keys_and_val={
            "is_study_viewer": True,
            "is_study_interviewer": True,
            "is_study_admin": True,
        },
        exception_dict_identifier="admin synthetic permission on deactivated study",
    )
    assert result["study_id"] == study_id


def test_no_permissions_study_is_open_to_users_without_permission_row():
    """Issue #194: a study with `no_permissions` must be listed and usable for every user,
    as viewer and interviewer, even without a study permission row. Study admin access
    still has to be granted explicitly.
    """
    study_data = create_test_study(study_name="TestNoPermissionsStudy", with_events=1)
    closed_study_data = create_test_study(
        study_name="TestNoPermissionsClosedStudy", with_events=0
    )
    study_id = str(study_data.study.id)
    req(f"/api/study/{study_id}", method="patch", b={"no_permissions": True})

    user_password = "noperm_pw_4471"
    test_user = create_test_user(
        user_name="no_permissions_study_user",
        password=user_password,
        email="no_permissions_study_user@test.com",
    )
    test_user_token = authorize_for_access_token(
        username=test_user.user_name,
        pw=user_password,
        set_as_global_default_login=False,
    )

    # Listed, while a regular study without a permission row stays hidden
    studies = req(
        "/api/study", method="get", q={"limit": 10000}, access_token=test_user_token
    )
    listed_ids = [s["id"] for s in studies["items"]]
    assert study_id in listed_ids
    assert str(closed_study_data.study.id) not in listed_ids

    # Per-study endpoints resolve the study instead of answering 404
    events = req(
        f"/api/study/{study_id}/event", method="get", access_token=test_user_token
    )
    event_ids = [e["id"] for e in events["items"]]
    assert event_ids

    # Interviewer role is granted
    req(
        f"/api/study/{study_id}/event/{event_ids[0]}/interview",
        method="post",
        b={"proband_external_id": "noperm-1", "proband_has_taken_meds": False},
        access_token=test_user_token,
    )

    # Study admin role is not granted: no study setup, no reordering of events
    req(
        f"/api/study/{study_id}/event",
        method="post",
        b={"name": "NoPermissionsUserEvent"},
        access_token=test_user_token,
        expected_http_code=403,
    )
    refusal = req(
        f"/api/study/{study_id}/event/order",
        method="post",
        b=event_ids,
        access_token=test_user_token,
        expected_http_code=403,
    )
    assert refusal["missing_capability"] == "study.configure"

    # The client derives its UI from /permissions/me, which must report the effective roles
    result = req(
        f"/api/study/{study_id}/permissions/me",
        method="get",
        access_token=test_user_token,
    )
    dict_must_contain(
        result,
        required_keys_and_val={
            "is_study_viewer": True,
            "is_study_interviewer": True,
            "is_study_admin": False,
        },
        exception_dict_identifier="no_permissions study /me",
    )
    assert result["user_id"] == str(test_user.id)

    # An explicit study-admin row still grants study admin on a `no_permissions` study
    from medlogserver.model.study_permission import StudyPermissonUpdate

    req(
        f"/api/study/{study_id}/permissions/{test_user.id}",
        method="put",
        b=dictyfy(StudyPermissonUpdate(is_study_admin=True)),
    )
    result = req(
        f"/api/study/{study_id}/permissions/me",
        method="get",
        access_token=test_user_token,
    )
    assert result["is_study_admin"] is True
    assert result["is_study_interviewer"] is True

    # An open study gives every user data.write somewhere: do not leave it open for the
    # tests that follow.
    req(f"/api/study/{study_id}", method="patch", b={"no_permissions": False})
