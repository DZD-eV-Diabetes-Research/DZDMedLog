"""Every route under /api declares exactly one access rule.

Routes that are not switched to the capability guards yet are listed, with the rule they will
get, in `access_route_allowlist.txt`. That list shrinks to zero. In-process: the FastAPI app is
built, but no server runs.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, Tuple

import pytest

from medlogserver.access.capabilities import CAPABILITIES, Capability, CapabilityScope
from medlogserver.access.guards import (
    AccessRuleKind,
    collect_route_rules,
    handler_calls_in_handler_check,
    unused_capabilities,
    used_capabilities,
)

pytestmark = pytest.mark.no_live_server

ALLOWLIST_PATH = Path(__file__).parent / "access_route_allowlist.txt"
REMOVED = "removed"
KINDS = {
    AccessRuleKind.PUBLIC,
    AccessRuleKind.LOGIN_ONLY,
    AccessRuleKind.REQUIRE_STUDY,
    AccessRuleKind.REQUIRE_GLOBAL,
    AccessRuleKind.REQUIRE_ANY_STUDY,
    AccessRuleKind.IN_HANDLER,
    REMOVED,
}
SINGLE_STUDY_CAP_KINDS = {AccessRuleKind.REQUIRE_STUDY, AccessRuleKind.REQUIRE_ANY_STUDY}


@dataclass(frozen=True)
class TargetRule:
    kind: str
    capabilities: FrozenSet[Capability]
    active: bool


def _parse_target(text: str) -> TargetRule:
    parts = text.split()
    kind = parts[0]
    capabilities = frozenset()
    active = False
    for part in parts[1:]:
        if part == "active":
            active = True
        else:
            capabilities = frozenset(
                Capability(capability_key) for capability_key in part.split(",")
            )
    return TargetRule(kind=kind, capabilities=capabilities, active=active)


def _parse_allowlist() -> Tuple[Dict[str, TargetRule], Dict[str, TargetRule]]:
    pending: Dict[str, TargetRule] = {}
    planned: Dict[str, TargetRule] = {}
    for line_no, raw in enumerate(ALLOWLIST_PATH.read_text().splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        route, _, target = line.partition("->")
        assert target, f"{ALLOWLIST_PATH.name}:{line_no}: missing '-> RULE'"
        words = route.split()
        bucket = pending
        if words[0] == "planned":
            bucket = planned
            words = words[1:]
        assert len(words) == 2, f"{ALLOWLIST_PATH.name}:{line_no}: expected 'METHOD PATH'"
        key = f"{words[0]} {words[1]}"
        assert key not in pending and key not in planned, (
            f"{ALLOWLIST_PATH.name}:{line_no}: '{key}' is listed twice"
        )
        bucket[key] = _parse_target(target.strip())
    return pending, planned


@pytest.fixture(scope="module")
def app_routes():
    from medlogserver.app import fast_api_app_container

    routes = collect_route_rules(fast_api_app_container.app)
    keys = [route.key for route in routes]
    assert len(keys) == len(set(keys)), "two routes share method and path"
    return {route.key: route for route in routes}


@pytest.fixture(scope="module")
def allowlist():
    return _parse_allowlist()


def test_allowlist_targets_are_well_formed(allowlist):
    pending, planned = allowlist
    for key, target in {**pending, **planned}.items():
        assert target.kind in KINDS, f"{key}: unknown rule kind '{target.kind}'"
        if target.kind in (AccessRuleKind.PUBLIC, AccessRuleKind.LOGIN_ONLY, REMOVED):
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


def test_every_api_route_declares_exactly_one_rule(app_routes, allowlist):
    pending, _ = allowlist
    problems = []
    for key, route in sorted(app_routes.items()):
        if len(route.rules) > 1:
            problems.append(f"{key}: declares {len(route.rules)} rules {route.rules}")
        elif not route.rules and key not in pending:
            problems.append(f"{key}: declares no access rule and is not in the allowlist")
        elif route.rules and key in pending:
            problems.append(
                f"{key}: declares {route.rules[0].describe()}, remove it from the allowlist"
            )
    assert not problems, "\n".join(problems)


def test_allowlist_names_only_existing_routes(app_routes, allowlist):
    pending, planned = allowlist
    missing = sorted(set(pending) - set(app_routes))
    assert not missing, f"listed in the allowlist but not a route: {missing}"
    exists = sorted(set(planned) & set(app_routes))
    assert not exists, f"listed as planned but the route exists now: {exists}"


def test_every_capability_has_a_route(app_routes, allowlist):
    pending, planned = allowlist
    rules = [rule for route in app_routes.values() for rule in route.rules]
    targets = list(pending.values()) + list(planned.values())
    used = used_capabilities(rules) | frozenset(
        capability for target in targets for capability in target.capabilities
    )
    assert set(CAPABILITIES) - used == set()
    # once the allowlist is empty, the declared rules alone must cover every capability
    if not pending and not planned:
        assert unused_capabilities(rules) == frozenset()


def test_in_handler_routes_call_their_checker(app_routes):
    forgotten = [
        key
        for key, route in app_routes.items()
        if any(rule.kind == AccessRuleKind.IN_HANDLER for rule in route.rules)
        and not handler_calls_in_handler_check(route.endpoint)
    ]
    assert not forgotten, f"in_handler() routes whose handler never checks: {forgotten}"


def test_study_rules_sit_only_on_routes_with_the_study_in_the_path(app_routes, allowlist):
    pending, planned = allowlist
    declared = {
        key
        for key, route in app_routes.items()
        if any(rule.kind == AccessRuleKind.REQUIRE_STUDY for rule in route.rules)
    }
    targets = {
        key
        for key, target in {**pending, **planned}.items()
        if target.kind == AccessRuleKind.REQUIRE_STUDY
    }
    wrong = sorted(key for key in declared | targets if "{study_id}" not in key)
    assert not wrong, f"RequireStudy on a path without {{study_id}}: {wrong}"
