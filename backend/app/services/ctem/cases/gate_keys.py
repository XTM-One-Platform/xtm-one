# SPDX-License-Identifier: Apache-2.0

"""The keys of the gate items of a case."""

from __future__ import annotations

#: The correlation keys of the work item a waiting gate opens, by gate key, for one case id
#: (``builtin_agents.CTEM_*_GATE_PREFIXES``: the personas and the "Gate answered" trigger use them).
GATE_ITEM_PREFIXES: dict[str, tuple[str, ...]] = {
    # #2798: the close at scoping of a case proven not affected, apart from the end-of-loop close.
    "ctem.scoping.not_relevant": ("ctem:scoping-not-relevant:",),
    "ctem.analyst_review": ("ctem:review:",),
    "ctem.validation.non_readonly": ("ctem:validation:", "ctem:f2:validate:"),
    "ctem.remediation.decision": ("ctem:remediation:",),
    "ctem.mobilize": ("ctem:f1:case-mobilize:", "ctem:f2:mobilize:"),
    # #2464: every gate of the catalog has its own key, so its record names its item and the page answers it.
    "ctem.production_change": ("ctem:production-change:",),
    "ctem.accept_risk": ("ctem:accept-risk:",),
    "ctem.close_without_retest": ("ctem:close-without-retest:",),
}


def item_keys(case_id: str) -> dict[str, str]:
    """``{correlation key: gate key}`` of every work item a gate of *case_id* may open."""
    return {prefix + case_id: gate for gate, prefixes in GATE_ITEM_PREFIXES.items() for prefix in prefixes}


#: Every key a CTEM loop mints starts with it (``builtin_agents.CTEM_KEY_PREFIX``).
GATE_KEY_PREFIX = "ctem:"


#: The key prefix of the work items whose ask is a CTEM gate card.
CTEM_KEY_PREFIX = "ctem:"


def is_gate_key(correlation_key: object) -> bool:
    """Whether *correlation_key* names a CTEM gate item (pure)."""
    return isinstance(correlation_key, str) and correlation_key.strip().startswith(CTEM_KEY_PREFIX)
