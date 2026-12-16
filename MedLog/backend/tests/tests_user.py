from typing import List, Dict
import json
import uuid

from utils import (
    req,
    dict_must_contain,
    create_test_study,
    TestDataContainerStudy,
)
from statics import (
    ADMIN_USER_EMAIL,
    ADMIN_USER_NAME,
)


def test_endpoint_user_crud():
    """Test user CRUD operations"""
    # Create test user data
    from medlogserver.model.user import UserCreate

    test_user_data = {
        "email": "test.user@example.com",
        "user_name": f"user_crud_test_{uuid.uuid4().hex[:8]}",
        "display_name": "Test User",
    }

    # Create new user
    new_user = req("api/user", method="post", b=test_user_data)

    dict_must_contain(
        new_user,
        required_keys=["id", "email", "display_name", "created_at"],
        required_keys_and_val={
            "email": test_user_data["email"],
            "display_name": test_user_data["display_name"],
        },
        exception_dict_identifier="create user response",
    )

    user_id = new_user["id"]

    # Update user
    update_data = {
        "display_name": "Updated Test User",
    }

    updated_user = req(f"api/user/{user_id}", method="patch", b=update_data)

    dict_must_contain(
        updated_user,
        required_keys=["id", "email", "display_name", "created_at"],
        required_keys_and_val={
            "display_name": update_data["display_name"],
            "email": test_user_data["email"],
        },
        exception_dict_identifier="update user response",
    )

    # Get user
    user = req(f"api/user/{user_id}", method="get")

    dict_must_contain(
        user,
        required_keys=["id", "email", "display_name", "created_at"],
        required_keys_and_val={
            "id": user_id,
            "email": test_user_data["email"],
            "display_name": update_data["display_name"],
        },
        exception_dict_identifier="get user response",
    )

    # List users
    users = req("api/user", method="get", q={"limit": 100000})

    dict_must_contain(
        users,
        required_keys=["total_count", "offset", "count", "items"],
        exception_dict_identifier="list users response",
    )

    # Should contain at least our test user
    assert any(u["id"] == user_id for u in users["items"])

    # Rights are given through the grants API
    grant = req(
        "api/access/grants",
        method="post",
        b={"user_id": user_id, "role": "user_manager", "scope": "instance"},
    )
    dict_must_contain(
        grant,
        required_keys_and_val={"user_id": user_id, "role": "user_manager", "scope": "instance"},
        exception_dict_identifier="grant response",
    )
