# SPDX-License-Identifier: Apache-2.0

"""The OpenAEV paths the CTEM code asks a reader for: one function per endpoint.

A CTEM pass reads OpenAEV through a reader of its own (it tries several identities, or keeps the caller's
session), so it takes a path and never calls the API itself. The id is quoted, unless the caller sends it as OpenAEV gave
it (``quoted=False``).
"""

from __future__ import annotations

from urllib.parse import quote

ENDPOINTS_SEARCH = "/api/endpoints/search"
SECURITY_PLATFORMS_SEARCH = "/api/security_platforms/search"
FINDINGS_SEARCH = "/api/findings/search"
SCENARIOS_SEARCH = "/api/scenarios/search"
PAYLOADS_SEARCH = "/api/payloads/search"
ATOMIC_TESTS_SEARCH = "/api/atomic-testings/search"
ATTACK_PATTERNS_SEARCH = "/api/attack_patterns/search"
AI_TARGETS_SEARCH = "/api/ai_targets/search"
ASSET_GROUPS_SEARCH = "/api/asset_groups/search"
#: Templates whose ``{id}`` the caller fills.
SIMULATION = "/api/exercises/{id}"
ATOMIC_TEST = "/api/atomic-testings/{id}"


def _q(ref: object, quoted: bool = True) -> str:
    return quote(str(ref), safe="") if quoted else str(ref)


def finding(finding_id: object) -> str:
    return f"/api/findings/{_q(finding_id)}"


def inject_findings_search(inject_id: object) -> str:
    return f"/api/findings/injects/{_q(inject_id)}/search"


def inject(inject_id: object) -> str:
    return f"/api/injects/{_q(inject_id)}"


def scenario(scenario_id: object, *, quoted: bool = True) -> str:
    return f"/api/scenarios/{_q(scenario_id, quoted)}"


def scenario_injects(scenario_id: object, *, quoted: bool = True) -> str:
    return f"/api/scenarios/{_q(scenario_id, quoted)}/injects"


def simulation(simulation_id: object, *, quoted: bool = True) -> str:
    return f"/api/exercises/{_q(simulation_id, quoted)}"


def simulation_injects(simulation_id: object, *, quoted: bool = True) -> str:
    return f"/api/exercises/{_q(simulation_id, quoted)}/injects"


def simulation_injects_search(simulation_id: object) -> str:
    return f"/api/exercises/{_q(simulation_id)}/injects/search"


def simulation_inject_results(simulation_id: object, *, quoted: bool = True) -> str:
    return f"/api/exercises/{_q(simulation_id, quoted)}/injects/results"


def asset_execution_traces(inject_id: object, asset_id: object) -> str:
    return f"/api/injects/execution-traces?injectId={_q(inject_id)}&targetId={_q(asset_id)}&targetType=ASSETS"


def injector_contract(contract_id: object, *, quoted: bool = True) -> str:
    return f"/api/injector_contracts/{_q(contract_id, quoted)}"


def endpoint(asset_id: object, *, quoted: bool = True) -> str:
    return f"/api/endpoints/{_q(asset_id, quoted)}"


def asset(asset_id: object) -> str:
    return f"/api/assets/{_q(asset_id)}"


def asset_group(group_id: object) -> str:
    return f"/api/asset_groups/{_q(group_id)}"
