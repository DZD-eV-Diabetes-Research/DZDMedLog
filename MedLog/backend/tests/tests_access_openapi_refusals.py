"""Refusals are described in the OpenAPI description.

The frontend client is generated from the OpenAPI description, so it only has types for
`reason`, `missing_capability` and the other fields of a refusal if every route that can refuse
describes that body. In-process: the FastAPI app is built, but no server runs.
"""

import datetime
from typing import Any, Dict, Set

import pytest

from medlogserver.access.capabilities import Capability
from medlogserver.access.errors import AccessDenied, DenialReason
from medlogserver.access.guards import collect_route_rules
from medlogserver.model.api_only.access import AccessDeniedResponse
from medlogserver.model.api_token_scope import TokenPreset

pytestmark = pytest.mark.no_live_server

ACCESS_DENIED_REFERENCE = "#/components/schemas/AccessDeniedResponse"


@pytest.fixture(scope="module")
def app():
    from medlogserver.app import fast_api_app_container

    return fast_api_app_container.app


@pytest.fixture(scope="module")
def openapi_schema(app) -> Dict[str, Any]:
    return app.openapi()


def _operation(openapi_schema: Dict[str, Any], method: str, path: str) -> Dict[str, Any]:
    return openapi_schema["paths"][path][method.lower()]


def _schema_references(response: Dict[str, Any]) -> Set[str]:
    schema = response.get("content", {}).get("application/json", {}).get("schema", {})
    alternatives = schema.get("anyOf", [schema])
    return {alternative["$ref"] for alternative in alternatives if "$ref" in alternative}


def _resolve(openapi_schema: Dict[str, Any], schema: Dict[str, Any]) -> Dict[str, Any]:
    if "$ref" not in schema:
        return schema
    return openapi_schema["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]


def test_access_denied_body_is_described_with_every_reason(openapi_schema):
    body = openapi_schema["components"]["schemas"]["AccessDeniedResponse"]
    assert set(body["required"]) == {"detail", "reason"}
    assert set(body["properties"]) == {
        "detail",
        "reason",
        "missing_capability",
        "roles_providing_it",
        "study_deactivated",
        "window_ends_at",
        "token_preset",
    }
    reason = _resolve(openapi_schema, body["properties"]["reason"])
    assert set(reason["enum"]) == {denial_reason.value for denial_reason in DenialReason}


@pytest.mark.parametrize("model_name", ["AccessGrantRead", "StudyAccessEntryRead"])
def test_reason_why_a_grant_is_not_revocable_is_described_with_every_reason(
    openapi_schema, model_name
):
    """The web client gets an enum, not a plain string, so it can tell the reasons apart."""
    property_schema = openapi_schema["components"]["schemas"][model_name]["properties"][
        "not_revocable_reason"
    ]
    alternatives = property_schema.get("anyOf", [property_schema])
    references = [alternative for alternative in alternatives if "$ref" in alternative]
    assert len(references) == 1, f"{model_name}.not_revocable_reason names no enum"
    reason = _resolve(openapi_schema, references[0])
    assert set(reason["enum"]) == {denial_reason.value for denial_reason in DenialReason}


def test_route_guarded_by_a_study_capability_describes_its_refusal(openapi_schema):
    operation = _operation(
        openapi_schema, "POST", "/api/study/{study_id}/interview/{interview_id}/intake"
    )
    refusal = operation["responses"]["403"]
    assert _schema_references(refusal) == {ACCESS_DENIED_REFERENCE}
    assert "`data.write`" in refusal["description"]
    assert "`token_scope`" in refusal["description"]


def test_every_route_that_can_refuse_describes_the_access_denied_body(app, openapi_schema):
    undescribed = []
    for route in collect_route_rules(app):
        if not any(rule.describe_refusals(route.method) for rule in route.rules):
            continue
        operation = openapi_schema["paths"].get(route.path, {}).get(route.method.lower())
        if operation is None:
            continue
        refusal = operation["responses"].get("403")
        if refusal is None or ACCESS_DENIED_REFERENCE not in _schema_references(refusal):
            undescribed.append(route.key)
    assert not undescribed, f"403 without the AccessDenied body: {undescribed}"


def test_routes_that_can_not_refuse_document_no_access_refusal(openapi_schema):
    # public
    assert "403" not in _operation(openapi_schema, "GET", "/api/health")["responses"]
    # login_only with a reading method: no token preset limits reading
    assert "403" not in _operation(openapi_schema, "GET", "/api/user/me")["responses"]


@pytest.mark.parametrize(
    "method, path",
    [
        ("DELETE", "/api/study/{study_id}/event/{event_id}/interview/{interview_id}"),
        ("DELETE", "/api/access/grants/{grant_id}"),
        ("PUT", "/api/user/{user_id}/deactivated"),
        ("POST", "/api/access/grants"),
    ],
)
def test_conflicts_answered_by_the_access_rules_describe_the_access_denied_body(
    openapi_schema, method, path
):
    conflict = _operation(openapi_schema, method, path)["responses"]["409"]
    assert ACCESS_DENIED_REFERENCE in _schema_references(conflict)


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/api/study/{study_id}/interview/{interview_id}/intake"),
        ("PATCH", "/api/study/{study_id}/interview/{interview_id}/intake/{intake_id}"),
    ],
)
def test_intake_write_routes_name_data_write_as_their_requirement(openapi_schema, method, path):
    description = _operation(openapi_schema, method, path)["description"]
    assert "`data.write`" in description
    assert "interviewer" not in description


def test_access_denied_body_with_every_field_fits_the_response_model():
    refusal = AccessDenied(
        detail="Löschen nicht möglich.",
        reason=DenialReason.TOKEN_SCOPE,
        missing_capability=Capability.DATA_WRITE,
        roles_providing_it=["Studienleitung", "Administration"],
        study_deactivated=True,
        window_ends_at=datetime.datetime(2026, 1, 2, 3, 4, 5),
        token_preset=str(TokenPreset.READ),
    )
    body = refusal.to_body()
    assert set(body) == set(AccessDeniedResponse.model_fields)
    AccessDeniedResponse.model_validate(body)
