"""Describe the refusals of the access rules in the OpenAPI description.

Every refusal answers with the body of `AccessDeniedResponse`. The generated frontend client
reads its types from the OpenAPI description, so the body has to be described on every
operation that can refuse. Writing that by hand on each route would drift from the rules, so
the 403 response is added from the access rule of each route (`describe_refusals()`). Routes
that refuse for more reasons than their rule, or answer 409 with an `AccessDenied` body,
declare that themselves with `access_denied_response()`; such a declaration is kept.
"""

from typing import Any, Callable, Dict, Union

from fastapi import FastAPI

from medlogserver.access.guards import collect_route_rules
from medlogserver.api.base import HTTPErrorResponeRepresentation
from medlogserver.model.api_only.access import AccessDeniedResponse

ACCESS_DENIED_SCHEMA_NAME = AccessDeniedResponse.__name__
_SCHEMA_REFERENCE_TEMPLATE = "#/components/schemas/{model}"


def access_denied_response(description: str) -> Dict[str, Any]:
    """A `responses` entry for a route that answers this status with an `AccessDenied`."""
    return {"model": AccessDeniedResponse, "description": description}


def access_denied_or_plain_error_response(description: str) -> Dict[str, Any]:
    """A `responses` entry for a status that the route also answers with a plain
    `HTTPException` (only `detail`), for example a feature switched off in the configuration."""
    return {
        "model": Union[AccessDeniedResponse, HTTPErrorResponeRepresentation],
        "description": description,
    }


def _add_access_denied_schemas(component_schemas: Dict[str, Any]) -> None:
    schema = AccessDeniedResponse.model_json_schema(
        ref_template=_SCHEMA_REFERENCE_TEMPLATE, mode="serialization"
    )
    # Nested models (the reason enum, the token preset) become components of their own, as
    # FastAPI does it. A component FastAPI already generated from a route is kept.
    for name, definition in schema.pop("$defs", {}).items():
        component_schemas.setdefault(name, definition)
    component_schemas.setdefault(ACCESS_DENIED_SCHEMA_NAME, schema)


def add_access_refusals_to_openapi(openapi_schema: Dict[str, Any], app: FastAPI) -> None:
    component_schemas = openapi_schema.setdefault("components", {}).setdefault("schemas", {})
    _add_access_denied_schemas(component_schemas)
    paths = openapi_schema.get("paths", {})
    for route in collect_route_rules(app):
        refusals = [rule.describe_refusals(route.method) for rule in route.rules]
        description = " ".join(refusal for refusal in refusals if refusal)
        operation = paths.get(route.path, {}).get(route.method.lower())
        # No operation: the route is excluded from the schema (`include_in_schema=False`).
        if not description or operation is None:
            continue
        operation.setdefault("responses", {}).setdefault(
            "403",
            {
                "description": description,
                "content": {
                    "application/json": {
                        "schema": {
                            "$ref": _SCHEMA_REFERENCE_TEMPLATE.format(
                                model=ACCESS_DENIED_SCHEMA_NAME
                            )
                        }
                    }
                },
            },
        )


def install_openapi_with_access_refusals(app: FastAPI) -> None:
    """Make `app.openapi()` (served as /openapi.json and dumped to `MedLog/openapi.json`)
    describe the refusals."""
    generate_openapi: Callable[[], Dict[str, Any]] = app.openapi

    def openapi_with_access_refusals() -> Dict[str, Any]:
        if app.openapi_schema is None:
            # FastAPI caches the schema in `app.openapi_schema`, so it is completed only once.
            add_access_refusals_to_openapi(generate_openapi(), app)
        return app.openapi_schema

    app.openapi = openapi_with_access_refusals
