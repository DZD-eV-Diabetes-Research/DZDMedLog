"""Bounds of the shared list parameters offset and limit.

Every list takes its offset and limit from `create_query_params_class`, so one list stands for
all of them. The route runs in a small in-process app with a fake CRUD, because the wrong answer
this guards against (500 from PostgreSQL on a negative OFFSET or LIMIT) needs no database to be
ruled out: the request must be refused before any query is built.
"""

import datetime
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from medlogserver.access.context import AccessContext, get_access_context
from medlogserver.access.errors import AccessDenied, access_denied_handler
from medlogserver.access.resolver import GrantInput, resolve
from medlogserver.access.roles import GrantScope, GrantSource
from medlogserver.api.routes import routes_user_management
from medlogserver.db.user import UserCRUD

pytestmark = pytest.mark.no_live_server


class _RecordingDirectoryCRUD:
    def __init__(self):
        self.listed_pages = []

    async def list_directory(self, search_text, pagination):
        self.listed_pages.append((pagination.offset, pagination.limit))
        return []

    async def count_directory(self, search_text):
        return 0


def _admin_client(user_crud: _RecordingDirectoryCRUD) -> TestClient:
    access = resolve(
        user_active=True,
        grants=[
            GrantInput(
                role="admin", scope=GrantScope.INSTANCE, source=GrantSource.MANUAL, study_id=None
            )
        ],
        studies=[],
        now=datetime.datetime(2026, 12, 16, 12, 0, 0),
    )
    context = AccessContext(user_id=uuid.uuid4(), user=None, access=access)

    async def fixed_context():
        return context

    app = FastAPI()
    app.add_exception_handler(AccessDenied, access_denied_handler)
    app.include_router(routes_user_management.fast_api_user_manage_router, prefix="/api")
    app.dependency_overrides[get_access_context] = fixed_context
    app.dependency_overrides[UserCRUD.get_crud] = lambda: user_crud
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "query", ["offset=-1", "limit=-5", "offset=-1&limit=-1"], ids=["offset", "limit", "both"]
)
def test_list_refuses_a_negative_offset_or_limit_as_invalid_request(query):
    user_crud = _RecordingDirectoryCRUD()
    response = _admin_client(user_crud).get(f"/api/user/directory?{query}")
    assert response.status_code == 422, response.text
    assert user_crud.listed_pages == []


def test_list_still_accepts_offset_zero_and_limit_zero():
    user_crud = _RecordingDirectoryCRUD()
    response = _admin_client(user_crud).get("/api/user/directory?offset=0&limit=0")
    assert response.status_code == 200, response.text
    assert user_crud.listed_pages == [(0, 0)]
