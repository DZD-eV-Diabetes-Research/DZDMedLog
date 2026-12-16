"""Route guards and the uniform error answers, in-process.

A small FastAPI app uses every rule kind. The access context is overridden with a resolver
result, so no database and no live server are involved.
"""

import datetime
import uuid

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Security
from fastapi.testclient import TestClient

from medlogserver.access.capabilities import Capability
from medlogserver.access.context import AccessContext, get_access_context
from medlogserver.access.errors import AccessDenied, access_denied_handler
from medlogserver.access.guards import (
    AccessRuleKind,
    InHandlerCheck,
    RequireAnyStudy,
    RequireGlobal,
    RequireStudy,
    StudyGuard,
    collect_route_rules,
    handler_calls_in_handler_check,
    in_handler,
    login_only,
    public,
    unused_capabilities,
)
from medlogserver.access.resolver import GrantInput, StudyState, resolve
from medlogserver.access.roles import GrantScope, GrantSource, RoleKey

pytestmark = pytest.mark.no_live_server

NOW = datetime.datetime(2026, 12, 14, 12, 0, 0)
STUDY_A = uuid.uuid4()
STUDY_B = uuid.uuid4()
DEACTIVATED_STUDY = uuid.uuid4()
STUDIES = [
    StudyState(STUDY_A),
    StudyState(STUDY_B),
    StudyState(DEACTIVATED_STUDY, deactivated=True),
]
NAMES = {STUDY_A: "Studie A", STUDY_B: "Studie B", DEACTIVATED_STUDY: "Alte Studie"}


def _context(*grants, studies=STUDIES) -> AccessContext:
    user_id = uuid.uuid4()
    access = resolve(
        user_active=True,
        grants=[
            GrantInput(role=role, scope=scope, source=GrantSource.MANUAL, study_id=study_id)
            for role, scope, study_id in grants
        ],
        studies=studies,
        now=NOW,
    )
    return AccessContext(user_id=user_id, user=None, access=access, study_names=NAMES)


def _app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(AccessDenied, access_denied_handler)

    @app.get("/api/study/{study_id}/data")
    async def read_data(guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ))):
        return {"study_id": str(guard.study_id), "can_export": guard.has(Capability.EXPORT_RUN)}

    @app.post("/api/study/{study_id}/data")
    async def write_data(guard: StudyGuard = Security(RequireStudy(Capability.DATA_WRITE))):
        return {"ok": True}

    @app.post("/api/study/{study_id}/event")
    async def create_event(
        guard: StudyGuard = Security(RequireStudy(Capability.STUDY_CONFIGURE, active=True)),
    ):
        return {"ok": True}

    @app.patch("/api/study/{study_id}")
    async def patch_study(guard: StudyGuard = Security(RequireStudy(Capability.STUDY_CONFIGURE))):
        return {"ok": True}

    @app.get("/api/user")
    async def list_users(context: AccessContext = Security(RequireGlobal(Capability.USER_READ))):
        return {"ok": True}

    @app.post("/api/drug/custom")
    async def custom_drug(
        context: AccessContext = Security(RequireAnyStudy(Capability.DATA_WRITE)),
    ):
        return {"ok": True}

    @app.get("/api/health", dependencies=[Depends(public)])
    async def health():
        return {"ok": True}

    @app.get("/api/user/me")
    async def me(context: AccessContext = Depends(login_only)):
        return {"user_id": str(context.user_id)}

    @app.get("/api/directory")
    async def directory(
        check: InHandlerCheck = Depends(
            in_handler([Capability.USER_READ, Capability.ACCESS_MANAGE])
        ),
    ):
        if not (
            check.has_global(Capability.USER_READ) or check.has_any_study(Capability.ACCESS_MANAGE)
        ):
            check.require_global(Capability.USER_READ)
        return {"ok": True}

    @app.get("/api/forgot-to-check")
    async def forgot(check: InHandlerCheck = Depends(in_handler([Capability.USER_READ]))):
        return {"ok": True}

    @app.get("/api/undeclared")
    async def undeclared(check: InHandlerCheck = Depends(in_handler([Capability.USER_READ]))):
        check.require_global(Capability.AUDIT_READ)
        return {"ok": True}

    @app.get("/api/no-rule")
    async def no_rule():
        return {"ok": True}

    return app


@pytest.fixture
def client_for():
    app = _app()

    def make(context_or_error):
        async def override():
            if isinstance(context_or_error, Exception):
                raise context_or_error
            return context_or_error

        app.dependency_overrides[get_access_context] = override
        return TestClient(app, raise_server_exceptions=False)

    return make


def test_study_route_without_study_view_answers_404(client_for):
    client = client_for(_context((RoleKey.VIEWER, GrantScope.STUDY, STUDY_A)))
    assert client.get(f"/api/study/{STUDY_B}/data").status_code == 404
    assert client.get(f"/api/study/{uuid.uuid4()}/data").status_code == 404


def test_study_route_with_capability_passes(client_for):
    client = client_for(_context((RoleKey.EXPORTER, GrantScope.STUDY, STUDY_A)))
    response = client.get(f"/api/study/{STUDY_A}/data")
    assert response.status_code == 200
    assert response.json() == {"study_id": str(STUDY_A), "can_export": True}


def test_missing_capability_answers_403_with_reason_and_roles(client_for):
    client = client_for(_context((RoleKey.VIEWER, GrantScope.STUDY, STUDY_A)))
    response = client.post(f"/api/study/{STUDY_A}/data")
    assert response.status_code == 403
    body = response.json()
    assert body["reason"] == "missing_capability"
    assert body["missing_capability"] == "data.write"
    assert body["roles_providing_it"] == ["Interviewer:in", "Studienleitung", "Administration"]
    assert "Studie A" in body["detail"]
    assert "Interviewer:in, Studienleitung und Administration" in body["detail"]


def test_capability_blocked_by_deactivation_answers_study_deactivated(client_for):
    client = client_for(_context((RoleKey.INTERVIEWER, GrantScope.STUDY, DEACTIVATED_STUDY)))
    assert client.get(f"/api/study/{DEACTIVATED_STUDY}/data").status_code == 200
    response = client.post(f"/api/study/{DEACTIVATED_STUDY}/data")
    assert response.status_code == 403
    body = response.json()
    assert body["reason"] == "study_deactivated"
    assert body["study_deactivated"] is True
    # the capability is held, only the deactivation blocks it
    assert "missing_capability" not in body
    assert "Alte Studie" in body["detail"]


def test_active_flag_refuses_deactivated_study_even_for_admin(client_for):
    client = client_for(_context((RoleKey.ADMIN, GrantScope.INSTANCE, None)))
    response = client.post(f"/api/study/{DEACTIVATED_STUDY}/event")
    assert response.status_code == 403
    assert response.json()["reason"] == "study_deactivated"
    # without the flag the same capability passes: the study can be reactivated
    assert client.patch(f"/api/study/{DEACTIVATED_STUDY}").status_code == 200
    assert client.post(f"/api/study/{STUDY_A}/event").status_code == 200


def test_active_route_names_the_missing_capability_when_reactivating_would_not_help(
    client_for,
):
    client = client_for(_context((RoleKey.VIEWER, GrantScope.STUDY, DEACTIVATED_STUDY)))
    response = client.post(f"/api/study/{DEACTIVATED_STUDY}/event")
    assert response.status_code == 403
    body = response.json()
    assert body["reason"] == "missing_capability"
    assert body["missing_capability"] == "study.configure"
    assert "study_deactivated" not in body
    assert body["roles_providing_it"] == [
        "Studienleitung",
        "Studienkoordination",
        "Administration",
    ]


def test_study_rule_reads_the_study_only_from_the_path(client_for):
    """On a route without {study_id} the caller can not pick the study to check."""
    app = FastAPI()

    @app.get("/api/no-study-in-path")
    async def no_study(guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ))):
        return {"ok": True}

    app.dependency_overrides[get_access_context] = lambda: _context(
        (RoleKey.VIEWER, GrantScope.STUDY, STUDY_A)
    )
    response = TestClient(app).get(f"/api/no-study-in-path?study_id={STUDY_A}")
    assert response.status_code == 422


def test_global_route_refuses_user_without_the_instance_capability(client_for):
    assert (
        client_for(_context((RoleKey.USER_MANAGER, GrantScope.INSTANCE, None)))
        .get("/api/user")
        .status_code
        == 200
    )
    response = client_for(_context((RoleKey.STUDY_ADMIN, GrantScope.STUDY, STUDY_A))).get(
        "/api/user"
    )
    assert response.status_code == 403
    assert response.json()["missing_capability"] == "user.read"


def test_any_study_route_ignores_capabilities_suppressed_by_deactivation(client_for):
    assert (
        client_for(_context((RoleKey.INTERVIEWER, GrantScope.STUDY, STUDY_B)))
        .post("/api/drug/custom")
        .status_code
        == 200
    )
    assert (
        client_for(_context((RoleKey.EXPORTER, GrantScope.STUDY, STUDY_B)))
        .post("/api/drug/custom")
        .status_code
        == 403
    )
    # on a deactivated study data.write is suppressed, so it does not count
    assert (
        client_for(_context((RoleKey.INTERVIEWER, GrantScope.STUDY, DEACTIVATED_STUDY)))
        .post("/api/drug/custom")
        .status_code
        == 403
    )


def test_any_study_route_counts_an_all_studies_grant_even_when_every_study_is_deactivated(
    client_for,
):
    # Deliberate: an all-studies grant also covers studies created later, so it counts for
    # "any study" whatever the state of the existing studies. The same role given on the
    # single study is bound to that study and blocked by its deactivation.
    only_deactivated_studies = [StudyState(DEACTIVATED_STUDY, deactivated=True)]
    all_studies_interviewer = _context(
        (RoleKey.INTERVIEWER, GrantScope.ALL_STUDIES, None), studies=only_deactivated_studies
    )
    assert client_for(all_studies_interviewer).post("/api/drug/custom").status_code == 200

    study_interviewer = _context(
        (RoleKey.INTERVIEWER, GrantScope.STUDY, DEACTIVATED_STUDY),
        studies=only_deactivated_studies,
    )
    response = client_for(study_interviewer).post("/api/drug/custom")
    assert response.status_code == 403
    assert response.json()["reason"] == "study_deactivated"


def test_public_route_needs_no_login(client_for):
    client = client_for(HTTPException(status_code=401, detail="Not authenticated"))
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/user/me").status_code == 401


def test_login_only_route_hands_the_users_context_to_the_handler(client_for):
    context = _context()
    assert client_for(context).get("/api/user/me").json() == {"user_id": str(context.user_id)}


def test_in_handler_route_passes_with_any_alternative_capability_and_refuses_without(client_for):
    assert (
        client_for(_context((RoleKey.STUDY_ADMIN, GrantScope.STUDY, STUDY_A)))
        .get("/api/directory")
        .status_code
        == 200
    )
    assert (
        client_for(_context((RoleKey.USER_MANAGER, GrantScope.INSTANCE, None)))
        .get("/api/directory")
        .status_code
        == 200
    )
    response = client_for(_context((RoleKey.INTERVIEWER, GrantScope.STUDY, STUDY_A))).get(
        "/api/directory"
    )
    assert response.status_code == 403
    assert response.json()["reason"] == "missing_capability"


def test_registry_detects_an_in_handler_route_that_forgets_the_check():
    endpoints = {route.key: route.endpoint for route in collect_route_rules(_app())}
    assert handler_calls_in_handler_check(endpoints["GET /api/directory"])
    assert handler_calls_in_handler_check(endpoints["GET /api/undeclared"])
    assert not handler_calls_in_handler_check(endpoints["GET /api/forgot-to-check"])
    # a route without in_handler() has nothing to call
    assert not handler_calls_in_handler_check(endpoints["GET /api/user"])


def _rule_that_checks(check: InHandlerCheck) -> None:
    check.require_global(Capability.USER_READ)


def _rule_that_only_reads(check: InHandlerCheck) -> None:
    print(check.context)


def _rule_that_delegates(check: InHandlerCheck) -> None:
    _rule_that_checks(check=check)


# The static check follows the checker only into the access package.
for _rule in (_rule_that_checks, _rule_that_only_reads, _rule_that_delegates):
    _rule.__module__ = "medlogserver.access.example_rules"


async def _handler_delegating_to_a_checking_rule(
    check: InHandlerCheck = Security(in_handler([Capability.USER_READ])),
):
    _rule_that_delegates(check)


async def _handler_delegating_to_a_rule_that_does_not_check(
    check: InHandlerCheck = Security(in_handler([Capability.USER_READ])),
):
    _rule_that_only_reads(check)


def test_registry_follows_the_check_into_access_rule_functions():
    assert handler_calls_in_handler_check(_handler_delegating_to_a_checking_rule)
    assert not handler_calls_in_handler_check(_handler_delegating_to_a_rule_that_does_not_check)


def test_in_handler_route_must_declare_what_it_checks():
    app = _app()
    app.dependency_overrides[get_access_context] = lambda: _context(
        (RoleKey.ADMIN, GrantScope.INSTANCE, None)
    )
    with pytest.raises(ValueError, match="not declared"):
        TestClient(app).get("/api/undeclared")


def test_in_handler_route_that_returns_unchecked_is_logged(client_for, monkeypatch):
    from medlogserver.access import guards

    logged = []
    monkeypatch.setattr(
        guards.log,
        "error",
        lambda message, *arguments, **keyword_arguments: logged.append(message),
    )
    client = client_for(_context((RoleKey.ADMIN, GrantScope.INSTANCE, None)))
    assert client.get("/api/forgot-to-check").status_code == 200
    assert len(logged) == 1 and "without an access check" in logged[0]
    client.get("/api/directory")
    assert len(logged) == 1


def test_route_registry_counts_rules_attached_when_including_a_router():
    router = APIRouter()

    @router.get("/user")
    async def list_users():
        return {"ok": True}

    @router.get("/study/{study_id}/data")
    async def read_data(guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ))):
        return {"ok": True}

    app = FastAPI()
    include_rule = RequireGlobal(Capability.USER_READ)
    app.include_router(router, prefix="/api", dependencies=[Security(include_rule)])
    rules = {route.key: route.rules for route in collect_route_rules(app)}
    assert rules["GET /api/user"] == (include_rule,)
    # the include rule plus the route rule: two rules, which the registry test refuses
    assert len(rules["GET /api/study/{study_id}/data"]) == 2


def test_rules_refuse_capabilities_of_the_wrong_scope():
    with pytest.raises(ValueError):
        RequireStudy(Capability.USER_READ)
    with pytest.raises(ValueError):
        RequireGlobal(Capability.DATA_READ)
    with pytest.raises(ValueError):
        RequireAnyStudy(Capability.AUDIT_READ)
    with pytest.raises(ValueError):
        in_handler([])


def test_route_registry_lists_the_rules_of_every_route():
    rules = {route.key: route.rules for route in collect_route_rules(_app())}
    assert rules["GET /api/no-rule"] == ()
    (read_rule,) = rules["GET /api/study/{study_id}/data"]
    assert read_rule.kind == AccessRuleKind.REQUIRE_STUDY
    assert read_rule.capabilities == {Capability.DATA_READ}
    (event_rule,) = rules["POST /api/study/{study_id}/event"]
    assert event_rule.active
    assert rules["GET /api/health"][0].kind == AccessRuleKind.PUBLIC
    assert rules["GET /api/user/me"][0].kind == AccessRuleKind.LOGIN_ONLY
    assert rules["GET /api/directory"][0].capabilities == {
        Capability.USER_READ,
        Capability.ACCESS_MANAGE,
    }
    used = [rule for route_rules in rules.values() for rule in route_rules]
    assert Capability.EXPORT_RUN in unused_capabilities(used)
    assert Capability.DATA_READ not in unused_capabilities(used)
