"""Route guards: every route under `/api` declares exactly one access rule.

Rule kinds:

* `RequireStudy(capability, active=False)`: the capability on the study of the `{study_id}`
  path parameter. Without `study.view` on that study the answer is 404. `active=True` additionally
  refuses a deactivated study (event and event type changes).
* `RequireGlobal(capability)`: instance capability.
* `RequireAnyStudy(capability)`: capability on at least one study.
* `public`: no login.
* `login_only`: any logged in user, no capability. A token whose preset only reads or exports
  may only read here (`token_scope.py`).
* `in_handler(capabilities)`: the requirement depends on the body or has alternatives. The handler
  checks it through the injected `InHandlerCheck`. The route registry test asserts that the
  handler calls the checker (`handler_calls_in_handler_check`).

Usage:

    @router.get("/study/{study_id}/interview")
    async def list_interviews(guard: StudyGuard = Security(RequireStudy(Capability.DATA_READ))):
        ...

`collect_route_rules(app)` lists the rules of every route, the route registry test uses it.
`describe_refusals()` of a rule says when it answers 403; the API description is built from it
(`api/access_refusal_docs.py`).
"""

import ast
from dataclasses import dataclass
import inspect
import textwrap
from typing import Callable, Dict, FrozenSet, Iterable, Iterator, List, Optional, Tuple
import uuid

from fastapi import Depends, FastAPI, Path, Request
from fastapi.routing import APIRoute

from medlogserver.access.capabilities import CAPABILITIES, Capability, CapabilityScope
from medlogserver.access.context import AccessContext, get_access_context
from medlogserver.access import errors
from medlogserver.access.resolver import StudyAccess
from medlogserver.access.token_scope import (
    READING_METHODS,
    assert_token_may_use_route_without_capability,
    raise_if_token_scope_hides_study,
    raise_if_token_scope_withholds_any_study_capability,
    raise_if_token_scope_withholds_global_capability,
    raise_if_token_scope_withholds_study_capability,
)
from medlogserver.log import get_logger

log = get_logger()


class AccessRuleKind:
    PUBLIC = "public"
    LOGIN_ONLY = "login_only"
    REQUIRE_STUDY = "RequireStudy"
    REQUIRE_GLOBAL = "RequireGlobal"
    REQUIRE_ANY_STUDY = "RequireAnyStudy"
    IN_HANDLER = "in_handler"


class AccessRule:
    """Base class of all route rules. The registry finds rules by this type."""

    kind: str = ""
    capabilities: FrozenSet[Capability] = frozenset()
    active: bool = False

    def describe(self) -> str:
        capabilities = ",".join(sorted(self.capabilities))
        parts = [self.kind]
        if capabilities:
            parts.append(capabilities)
        if self.active:
            parts.append("active")
        return " ".join(parts)

    def __repr__(self) -> str:
        return f"<{self.describe()}>"

    def describe_refusals(self, http_method: str) -> Optional[str]:
        """English text for the API description: when this rule answers 403. `None` if it
        never refuses a request with that method."""
        return None


# Every capability rule can refuse because of the API token, also when the user holds the right.
_TOKEN_SCOPE_REFUSAL = "the API token of the request does not cover it (`token_scope`)"


def _capability_list(capabilities: Iterable[Capability]) -> str:
    return ", ".join(f"`{capability}`" for capability in sorted(capabilities))


def _join_refusals(refusals: List[str]) -> str:
    return "Refused when " + "; or ".join(refusals) + "."


def _require_scope(capability: Capability, scope: CapabilityScope, rule: str):
    if CAPABILITIES[capability].scope != scope:
        raise ValueError(f"{rule} needs a {scope} capability, '{capability}' is not one")


@dataclass
class StudyGuard:
    """What a passed `RequireStudy` hands to the handler."""

    context: AccessContext
    study_id: uuid.UUID
    study_access: StudyAccess

    @property
    def user(self):
        return self.context.user

    def has(self, capability: Capability) -> bool:
        return capability in self.study_access.capabilities


def check_study_capability(
    context: AccessContext, study_id: uuid.UUID, capability: Capability, active: bool = False
) -> StudyAccess:
    """Raise the uniform error unless the context holds `capability` on `study_id`."""
    study_access = context.access.study(study_id)
    if study_access is None or not study_access.can_view():
        raise_if_token_scope_hides_study(context, study_id)
        raise errors.study_not_found(study_id)
    name = context.study_name(study_id)
    held = capability in study_access.capabilities
    if not held and capability not in study_access.suppressed_by_deactivation:
        # Without the capability, reactivating the study would not help: say what is missing.
        raise_if_token_scope_withholds_study_capability(context, capability, study_id)
        raise errors.missing_capability(capability, name)
    if not held or (active and study_access.deactivated):
        raise errors.study_deactivated(name)
    return study_access


def check_global_capability(context: AccessContext, capability: Capability) -> None:
    if not context.access.has_global(capability):
        raise_if_token_scope_withholds_global_capability(context, capability)
        raise errors.missing_capability(capability)


def check_any_study_capability(context: AccessContext, capability: Capability) -> None:
    if context.access.has_any_study(capability):
        return
    if context.access.has_any_study_only_suppressed(capability):
        raise errors.capability_only_on_deactivated_studies(capability)
    raise_if_token_scope_withholds_any_study_capability(context, capability)
    raise errors.missing_capability(capability)


class RequireStudy(AccessRule):
    kind = AccessRuleKind.REQUIRE_STUDY

    def __init__(self, capability: Capability, active: bool = False):
        _require_scope(capability, CapabilityScope.STUDY, "RequireStudy")
        self.capability = capability
        self.capabilities = frozenset({capability})
        self.active = active

    async def __call__(
        self,
        # Path(): on a route without {study_id} every request answers 422, instead of
        # reading the study from a query parameter the caller chooses. The route registry
        # test also refuses RequireStudy on such a path.
        study_id: uuid.UUID = Path(),
        context: AccessContext = Depends(get_access_context),
    ) -> StudyGuard:
        study_access = check_study_capability(context, study_id, self.capability, self.active)
        return StudyGuard(context=context, study_id=study_id, study_access=study_access)

    def describe_refusals(self, http_method: str) -> Optional[str]:
        refusals = [f"the caller lacks `{self.capability}` on the study (`missing_capability`)"]
        if self.active or CAPABILITIES[self.capability].blocked_when_study_deactivated:
            refusals.append("the study is deactivated (`study_deactivated`)")
        refusals.append(_TOKEN_SCOPE_REFUSAL)
        return _join_refusals(refusals)


class RequireGlobal(AccessRule):
    kind = AccessRuleKind.REQUIRE_GLOBAL

    def __init__(self, capability: Capability):
        _require_scope(capability, CapabilityScope.INSTANCE, "RequireGlobal")
        self.capability = capability
        self.capabilities = frozenset({capability})

    async def __call__(self, context: AccessContext = Depends(get_access_context)) -> AccessContext:
        check_global_capability(context, self.capability)
        return context

    def describe_refusals(self, http_method: str) -> Optional[str]:
        return _join_refusals(
            [f"the caller lacks `{self.capability}` (`missing_capability`)", _TOKEN_SCOPE_REFUSAL]
        )


class RequireAnyStudy(AccessRule):
    kind = AccessRuleKind.REQUIRE_ANY_STUDY

    def __init__(self, capability: Capability):
        _require_scope(capability, CapabilityScope.STUDY, "RequireAnyStudy")
        self.capability = capability
        self.capabilities = frozenset({capability})

    async def __call__(self, context: AccessContext = Depends(get_access_context)) -> AccessContext:
        check_any_study_capability(context, self.capability)
        return context

    def describe_refusals(self, http_method: str) -> Optional[str]:
        refusals = [f"the caller lacks `{self.capability}` in every study (`missing_capability`)"]
        if CAPABILITIES[self.capability].blocked_when_study_deactivated:
            refusals.append(
                "the caller holds it only in deactivated studies (`study_deactivated`)"
            )
        refusals.append(_TOKEN_SCOPE_REFUSAL)
        return _join_refusals(refusals)


class _Public(AccessRule):
    kind = AccessRuleKind.PUBLIC

    async def __call__(self) -> None:
        return None


class _LoginOnly(AccessRule):
    kind = AccessRuleKind.LOGIN_ONLY

    async def __call__(
        self, request: Request, context: AccessContext = Depends(get_access_context)
    ) -> AccessContext:
        # Loading the context authenticates the request (401 otherwise).
        assert_token_may_use_route_without_capability(context, request.method)
        return context

    def describe_refusals(self, http_method: str) -> Optional[str]:
        if http_method in READING_METHODS:
            return None
        return _join_refusals(
            ["the request uses an API token whose preset only reads or exports (`token_scope`)"]
        )


public = _Public()
login_only = _LoginOnly()


class InHandlerCheck:
    """Checker handed to an `in_handler` route. Every check marks the request as checked."""

    def __init__(self, context: AccessContext, declared: FrozenSet[Capability]):
        self.context = context
        self.declared = declared
        self.checked = False

    def _assert_declared(self, capability: Capability):
        if capability not in self.declared:
            raise ValueError(
                f"Capability '{capability}' is checked in the handler but not declared in in_handler()"
            )

    def mark_checked(self) -> None:
        """For checks that are not capability checks (e.g. "only for admins via R5")."""
        self.checked = True

    def require_study(
        self, capability: Capability, study_id: uuid.UUID, active: bool = False
    ) -> StudyAccess:
        self._assert_declared(capability)
        self.checked = True
        return check_study_capability(self.context, study_id, capability, active)

    def require_study_one_of(
        self, capabilities: Iterable[Capability], study_id: uuid.UUID
    ) -> StudyAccess:
        """At least one of the capabilities on the study (alternatives like "delete any" or
        "delete own"). Refuses like `require_study` with the first capability."""
        capabilities = list(capabilities)
        for capability in capabilities:
            self._assert_declared(capability)
        self.checked = True
        study_access = self.context.access.study(study_id)
        if study_access is not None and any(
            capability in study_access.capabilities for capability in capabilities
        ):
            return study_access
        if study_access is not None:
            suppressed = [
                capability
                for capability in capabilities
                if capability in study_access.suppressed_by_deactivation
            ]
            if suppressed:
                return check_study_capability(self.context, study_id, suppressed[0])
        return check_study_capability(self.context, study_id, capabilities[0])

    def require_global(self, capability: Capability) -> None:
        self._assert_declared(capability)
        self.checked = True
        check_global_capability(self.context, capability)

    def require_any_study(self, capability: Capability) -> None:
        self._assert_declared(capability)
        self.checked = True
        check_any_study_capability(self.context, capability)

    def has_study(self, capability: Capability, study_id: uuid.UUID) -> bool:
        self._assert_declared(capability)
        self.checked = True
        return self.context.access.has_study(capability, study_id)

    def has_global(self, capability: Capability) -> bool:
        self._assert_declared(capability)
        self.checked = True
        return self.context.access.has_global(capability)

    def has_any_study(self, capability: Capability) -> bool:
        self._assert_declared(capability)
        self.checked = True
        return self.context.access.has_any_study(capability)


class in_handler(AccessRule):
    kind = AccessRuleKind.IN_HANDLER

    def __init__(self, capabilities: Iterable[Capability]):
        self.capabilities = frozenset(capabilities)
        if not self.capabilities:
            raise ValueError("in_handler() needs the capabilities the handler checks")

    def describe_refusals(self, http_method: str) -> Optional[str]:
        refusals = ["a required capability is missing (`missing_capability`)"]
        if any(
            CAPABILITIES[capability].blocked_when_study_deactivated
            for capability in self.capabilities
        ):
            refusals.append("the study is deactivated (`study_deactivated`)")
        refusals.append(_TOKEN_SCOPE_REFUSAL)
        return (
            f"Depending on the request, the handler checks "
            f"{_capability_list(self.capabilities)}. {_join_refusals(refusals)} The "
            "description of the operation names further rules, if any."
        )

    async def __call__(self, context: AccessContext = Depends(get_access_context)):
        check = InHandlerCheck(context, self.capabilities)
        failed = False
        try:
            yield check
        except Exception:
            failed = True
            raise
        finally:
            # The response is already decided here, so this can only report. The route
            # registry test makes sure every in_handler() handler calls the checker
            # (`handler_calls_in_handler_check`).
            if not failed and not check.checked:
                log.error("The handler of an in_handler() route returned without an access check")


def _in_handler_parameter_names(endpoint: Callable) -> List[str]:
    names = []
    for name, parameter in inspect.signature(endpoint).parameters.items():
        dependency = getattr(parameter.default, "dependency", None)
        if isinstance(dependency, in_handler):
            names.append(name)
    return names


def handler_calls_in_handler_check(endpoint: Callable) -> bool:
    """True if the handler calls a method of its `InHandlerCheck` parameter, directly or
    through functions of the `medlogserver.access` package it hands the checker to.

    Static check over the source, used by the route registry test.
    """
    names = _in_handler_parameter_names(endpoint)
    return bool(names) and _function_calls_check(endpoint, frozenset(names))


# How deep the static check follows the checker into access rule functions.
_MAXIMUM_DELEGATION_DEPTH = 4


def _access_function_called(caller: Callable, call: ast.Call) -> Optional[Callable]:
    """The function of the `medlogserver.access` package that `call` calls, if any."""
    if not isinstance(call.func, ast.Name):
        return None
    callee = getattr(caller, "__globals__", {}).get(call.func.id)
    if not inspect.isfunction(callee):
        return None
    callee = inspect.unwrap(callee)
    if not callee.__module__.startswith("medlogserver.access"):
        return None
    return callee


def _parameters_receiving(callee: Callable, call: ast.Call, names: FrozenSet[str]) -> List[str]:
    """Parameter names of `callee` that receive one of the variables `names` in `call`."""
    parameter_names = list(inspect.signature(callee).parameters)
    receiving = []
    for position, argument in enumerate(call.args):
        if isinstance(argument, ast.Name) and argument.id in names:
            if position < len(parameter_names):
                receiving.append(parameter_names[position])
    for keyword in call.keywords:
        if isinstance(keyword.value, ast.Name) and keyword.value.id in names and keyword.arg:
            receiving.append(keyword.arg)
    return receiving


def _function_calls_check(function: Callable, names: FrozenSet[str], depth: int = 0) -> bool:
    if depth > _MAXIMUM_DELEGATION_DEPTH:
        return False
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in names
            and node.func.attr in _CHECK_METHODS
        ):
            return True
        callee = _access_function_called(function, node)
        if callee is None:
            continue
        receiving = _parameters_receiving(callee, node, names)
        if receiving and _function_calls_check(callee, frozenset(receiving), depth + 1):
            return True
    return False


_CHECK_METHODS = frozenset(
    {
        "mark_checked",
        "require_study",
        "require_study_one_of",
        "require_global",
        "require_any_study",
        "has_study",
        "has_global",
        "has_any_study",
    }
)


# ── route registry ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RouteRules:
    method: str
    path: str
    endpoint: Callable
    rules: Tuple[AccessRule, ...]

    @property
    def key(self) -> str:
        return f"{self.method} {self.path}"


def _include_rules(dependencies) -> List[AccessRule]:
    """Rules attached with `include_router(..., dependencies=[...])`."""
    return [
        dependency.dependency
        for dependency in dependencies or []
        if isinstance(dependency.dependency, AccessRule)
    ]


def _iter_api_routes(
    routes, prefix: str = "", inherited: Tuple[AccessRule, ...] = ()
) -> Iterator[Tuple[str, APIRoute, Tuple[AccessRule, ...]]]:
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, route, inherited
        elif hasattr(route, "original_router"):
            # FastAPI >= 0.16x keeps included routers as wrappers. Dependencies given to
            # include_router() live on the wrapper, not on the original routes.
            yield from _iter_api_routes(
                route.original_router.routes,
                prefix + route.include_context.prefix,
                inherited + tuple(_include_rules(route.include_context.dependencies)),
            )


def _rules_of(dependant) -> List[AccessRule]:
    found: List[AccessRule] = []
    for sub_dependant in dependant.dependencies:
        if isinstance(sub_dependant.call, AccessRule):
            found.append(sub_dependant.call)
        found.extend(_rules_of(sub_dependant))
    return found


def collect_route_rules(app: FastAPI, path_prefix: str = "/api") -> List[RouteRules]:
    result = []
    for path, route, inherited in _iter_api_routes(app.routes):
        if not path.startswith(path_prefix):
            continue
        # a rule reachable through several dependency paths counts once
        rules = tuple(dict.fromkeys([*inherited, *_rules_of(route.dependant)]))
        for method in sorted(route.methods):
            result.append(
                RouteRules(method=method, path=path, endpoint=route.endpoint, rules=rules)
            )
    return result


def used_capabilities(rules: Iterable[AccessRule]) -> FrozenSet[Capability]:
    used = set()
    for rule in rules:
        used |= rule.capabilities
    return frozenset(used)


def unused_capabilities(rules: Iterable[AccessRule]) -> FrozenSet[Capability]:
    return frozenset(CAPABILITIES) - used_capabilities(rules)


def check_every_capability_has_a_route(app: FastAPI) -> None:
    """Refuse to start when no route requires some capability. Roles would then hold a right
    that guards nothing, which usually means a route lost its rule."""
    rules = [rule for route in collect_route_rules(app) for rule in route.rules]
    unused = unused_capabilities(rules)
    if unused:
        raise RuntimeError(f"No route requires the capabilities {', '.join(sorted(unused))}")
