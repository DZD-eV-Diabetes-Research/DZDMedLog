"""Every route under /api declares exactly one access rule, and it is the rule of the target
table.

`access_route_targets.txt` lists every route with the rule it must declare. Routes not yet
switched to the capability guards are marked `pending`, routes of the planned access API
`planned`. Comparing declared and target rule means a route can not drift to a weaker rule
unnoticed: changing who may do what needs a change of the table. In-process: the FastAPI app
is built, but no server runs.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet

import pytest

from medlogserver.access.capabilities import CAPABILITIES, Capability, CapabilityScope
from medlogserver.access.guards import (
    AccessRule,
    AccessRuleKind,
    RequireGlobal,
    check_every_capability_has_a_route,
    collect_route_rules,
    handler_calls_in_handler_check,
    unused_capabilities,
    used_capabilities,
)

pytestmark = pytest.mark.no_live_server

TARGETS_PATH = Path(__file__).parent / "access_route_targets.txt"
PENDING = "pending"
PLANNED = "planned"
SWITCHED = "switched"
KINDS = {
    AccessRuleKind.PUBLIC,
    AccessRuleKind.LOGIN_ONLY,
    AccessRuleKind.REQUIRE_STUDY,
    AccessRuleKind.REQUIRE_GLOBAL,
    AccessRuleKind.REQUIRE_ANY_STUDY,
    AccessRuleKind.IN_HANDLER,
}
SINGLE_STUDY_CAP_KINDS = {AccessRuleKind.REQUIRE_STUDY, AccessRuleKind.REQUIRE_ANY_STUDY}


@dataclass(frozen=True)
class TargetRule:
    state: str
    kind: str
    capabilities: FrozenSet[Capability]
    active: bool
    removed: bool

    def matches(self, rule: AccessRule) -> bool:
        return (
            rule.kind == self.kind
            and rule.capabilities == self.capabilities
            and rule.active == self.active
        )

    def describe(self) -> str:
        parts = [self.kind]
        if self.capabilities:
            parts.append(",".join(sorted(self.capabilities)))
        if self.active:
            parts.append("active")
        return " ".join(parts)


def _parse_target(state: str, text: str) -> TargetRule:
    parts = text.split()
    kind = parts[0]
    capabilities = frozenset()
    active = removed = False
    for part in parts[1:]:
        if part == "active":
            active = True
        elif part == "removed":
            removed = True
        else:
            capabilities = frozenset(
                Capability(capability_key) for capability_key in part.split(",")
            )
    return TargetRule(
        state=state, kind=kind, capabilities=capabilities, active=active, removed=removed
    )


def _parse_targets() -> Dict[str, TargetRule]:
    targets: Dict[str, TargetRule] = {}
    for line_number, line_text in enumerate(TARGETS_PATH.read_text().splitlines(), start=1):
        line = line_text.strip()
        if not line or line.startswith("#"):
            continue
        route, _, target = line.partition("->")
        assert target, f"{TARGETS_PATH.name}:{line_number}: missing '-> RULE'"
        words = route.split()
        state = SWITCHED
        if words[0] in (PENDING, PLANNED):
            state = words[0]
            words = words[1:]
        assert len(words) == 2, f"{TARGETS_PATH.name}:{line_number}: expected 'METHOD PATH'"
        key = f"{words[0]} {words[1]}"
        assert key not in targets, f"{TARGETS_PATH.name}:{line_number}: '{key}' is listed twice"
        targets[key] = _parse_target(state, target.strip())
    return targets


@pytest.fixture(scope="module")
def app_routes():
    from medlogserver.app import fast_api_app_container

    routes = collect_route_rules(fast_api_app_container.app)
    keys = [route.key for route in routes]
    assert len(keys) == len(set(keys)), "two routes share method and path"
    return {route.key: route for route in routes}


@pytest.fixture(scope="module")
def targets():
    return _parse_targets()


def test_target_rules_are_well_formed(targets):
    for key, target in targets.items():
        assert target.kind in KINDS, f"{key}: unknown rule kind '{target.kind}'"
        if target.kind in (AccessRuleKind.PUBLIC, AccessRuleKind.LOGIN_ONLY):
            assert not target.capabilities, f"{key}: {target.kind} takes no capability"
        else:
            assert target.capabilities, f"{key}: {target.kind} needs a capability"
        if target.kind in SINGLE_STUDY_CAP_KINDS:
            (capability,) = target.capabilities
            assert CAPABILITIES[capability].scope == CapabilityScope.STUDY, key
        if target.kind == AccessRuleKind.REQUIRE_GLOBAL:
            (capability,) = target.capabilities
            assert CAPABILITIES[capability].scope == CapabilityScope.INSTANCE, key
        if target.active:
            assert target.kind == AccessRuleKind.REQUIRE_STUDY, f"{key}: active needs RequireStudy"


def test_every_api_route_declares_its_target_rule(app_routes, targets):
    problems = []
    for key, route in sorted(app_routes.items()):
        target = targets.get(key)
        if target is None:
            problems.append(f"{key}: not listed in {TARGETS_PATH.name}")
        elif len(route.rules) > 1:
            problems.append(f"{key}: declares {len(route.rules)} rules {route.rules}")
        elif target.state == PENDING:
            if route.rules:
                problems.append(
                    f"{key}: declares {route.rules[0].describe()}, drop 'pending' in the table"
                )
        elif not route.rules:
            problems.append(f"{key}: declares no access rule, target is {target.describe()}")
        elif not target.matches(route.rules[0]):
            problems.append(
                f"{key}: declares {route.rules[0].describe()}, target is {target.describe()}"
            )
    assert not problems, "\n".join(problems)


def test_target_table_names_only_existing_routes(app_routes, targets):
    existing = {key for key, target in targets.items() if target.state != PLANNED}
    missing = sorted(existing - set(app_routes))
    assert not missing, f"listed in the target table but not a route: {missing}"
    planned = {key for key, target in targets.items() if target.state == PLANNED}
    exists = sorted(planned & set(app_routes))
    assert not exists, f"listed as planned but the route exists now: {exists}"


def test_every_capability_has_a_route(app_routes, targets):
    assert set(CAPABILITIES) - used_capabilities(targets.values()) == set()
    # once nothing is pending or planned, the declared rules alone must cover every capability
    if all(target.state == SWITCHED for target in targets.values()):
        rules = [rule for route in app_routes.values() for rule in route.rules]
        assert unused_capabilities(rules) == frozenset()


def test_startup_refuses_routes_that_leave_a_capability_unused():
    from fastapi import FastAPI, Security

    from medlogserver.app import fast_api_app_container

    app = FastAPI()

    @app.get("/api/only-one-rule")
    def only_one_rule(context=Security(RequireGlobal(Capability.SYSTEM_MANAGE))):
        return None

    with pytest.raises(RuntimeError) as refusal:
        check_every_capability_has_a_route(app)
    unused = ", ".join(sorted(set(CAPABILITIES) - {Capability.SYSTEM_MANAGE}))
    assert str(refusal.value) == f"No route requires the capabilities {unused}"
    check_every_capability_has_a_route(fast_api_app_container.app)


def test_in_handler_routes_call_their_checker(app_routes):
    forgotten = [
        key
        for key, route in app_routes.items()
        if any(rule.kind == AccessRuleKind.IN_HANDLER for rule in route.rules)
        and not handler_calls_in_handler_check(route.endpoint)
    ]
    assert not forgotten, f"in_handler() routes whose handler never checks: {forgotten}"


def test_study_rules_sit_only_on_routes_with_the_study_in_the_path(app_routes, targets):
    declared = {
        key
        for key, route in app_routes.items()
        if any(rule.kind == AccessRuleKind.REQUIRE_STUDY for rule in route.rules)
    }
    from_targets = {
        key for key, target in targets.items() if target.kind == AccessRuleKind.REQUIRE_STUDY
    }
    wrong = sorted(key for key in declared | from_targets if "{study_id}" not in key)
    assert not wrong, f"RequireStudy on a path without {{study_id}}: {wrong}"


def test_no_api_route_is_hidden_behind_an_earlier_route_with_a_path_parameter():
    """FastAPI matches routes in registration order: `/user/{user_id}` registered before
    `/user/directory` would take "directory" as a user id and answer 422."""
    import re

    from medlogserver.access.guards import _iter_api_routes
    from medlogserver.app import fast_api_app_container

    ordered = [
        (path, method)
        for path, route, _ in _iter_api_routes(fast_api_app_container.app.routes)
        if path.startswith("/api")
        for method in route.methods
    ]
    problems = []
    for position, (earlier_path, method) in enumerate(ordered):
        if "{" not in earlier_path:
            continue
        pattern = re.compile(re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(earlier_path)))
        for later_path, later_method in ordered[position + 1 :]:
            literal = re.sub(r"\{[^}]+\}", "parameter-value", later_path)
            if later_method == method and later_path != earlier_path and pattern.fullmatch(literal):
                problems.append(f"{method} {later_path} is hidden behind {earlier_path}")
    assert not problems, "\n".join(problems)
