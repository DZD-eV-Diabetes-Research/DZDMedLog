from typing import List, Dict
import json
import uuid

import requests
from utils import (
    req,
    dict_must_contain,
    list_contains_dict_that_must_contain,
    find_first_dict_in_list,
    create_test_user,
    dictyfy,
    authorize_for_access_token,
)
from statics import ADMIN_USER_EMAIL, ADMIN_USER_NAME, TEST_USER_NAME, TEST_USER_PW


class Helper:
    @classmethod
    def get_user_id_by_username(cls, name: str):
        all_users = req("api/user", q={"incl_deactivated": True, "limit": 100000})["items"]
        return find_first_dict_in_list(
            all_users,
            required_keys_and_val={"user_name": name},
            raise_if_not_found=False,
        )


def test_user_me():
    res = req("api/user/me")
    dict_must_contain(
        res,
        {"email": ADMIN_USER_EMAIL, "user_name": ADMIN_USER_NAME},
        exception_dict_identifier="user/me object",
    )


def test_user_create_with_no_password():
    # Users are never deleted: on a kept database the account exists from an earlier run.
    user_init_data = {
        "email": "test_user_wo_pw@test.com",
        "display_name": "aintgot nopw",
        "user_name": TEST_USER_NAME,
    }
    res = req("api/user", "post", b=user_init_data, tolerated_error_codes=[409])
    if "id" in res:
        dict_must_contain(res, user_init_data, required_keys=["created_at", "roles", "id"])


def test_user_list_with_deactivted():
    res = req("api/user", q={"incl_deactivated": True, "limit": 100000})
    list_contains_dict_that_must_contain(
        res["items"],
        {"email": ADMIN_USER_EMAIL, "user_name": ADMIN_USER_NAME},
        exception_dict_identifier="test_user_list admin",
    )
    list_contains_dict_that_must_contain(
        res["items"],
        {"email": "test_user_wo_pw@test.com", "user_name": TEST_USER_NAME},
        exception_dict_identifier="test_user_list ",
    )


def test_user_list_with_active_only():
    res = req("api/user", q={"limit": 100000})
    list_contains_dict_that_must_contain(
        res["items"],
        {"email": ADMIN_USER_EMAIL, "user_name": ADMIN_USER_NAME},
        exception_dict_identifier="test_user_list admin",
    )


def test_set_other_user_password_as_admin():
    from medlogserver.model.user import User

    user_name = f"test_set_other_user_password_as_admin_{uuid.uuid4().hex[:8]}"
    password = "rwes79i3qwehkfbdsjh"
    user_raw = req(
        "api/user",
        method="post",
        b={"user_name": user_name, "email": f"{user_name}@t.com"},
    )
    print("user_raw", user_raw)

    user = User.model_validate(user_raw)
    # set user password
    from medlogserver.api.routes.routes_user_management import set_user_password

    user_res = req(
        f"/api/user/{user.id}/password",
        method="put",
        f={"new_password": password, "new_password_repeated": password},
    )
    print("user_res", user_res)
    access_token = authorize_for_access_token(
        user_name, pw=password, set_as_global_default_login=False
    )
    print("access_token", access_token)
    assert access_token != ""
    assert access_token is not None
    assert " " not in access_token


# def run_all_tests_users():
#    test_user_create_with_no_password()


def test_get_deactivated_user():
    # regression test for issue #192
    from medlogserver.model.user import User

    user_name = f"test_get_deactivated_user_{uuid.uuid4().hex[:8]}"
    user_raw = req(
        "api/user",
        method="post",
        b={"user_name": user_name, "email": f"{user_name}@t.com"},
    )
    user = User.model_validate(user_raw)

    req(f"api/user/{user.id}/deactivated", method="put", b={"deactivated": True})
    res = req(f"api/user/{user.id}")
    dict_must_contain(
        res,
        {"id": str(user.id), "user_name": user_name, "deactivated": True},
        exception_dict_identifier="deactivated user",
    )

    req(f"api/user/{uuid.uuid4()}", expected_http_code=404)
