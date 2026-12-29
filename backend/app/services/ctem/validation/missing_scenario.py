# SPDX-License-Identifier: Apache-2.0

"""The ask for a missing scenario."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services.ctem.core.card_leads import MISSING_LEAD, has_lead

#: The question of a card whose case has no scenario yet: none of its options launches anything.
MISSING_QUESTION = "No OpenAEV scenario was built for this threat: how should the case go on?"


#: The options of a card whose scenario is missing (#4964): never a launch.
MISSING_OPTIONS: tuple[dict[str, str], ...] = (
    {
        "key": "A",
        "label": "Retry the coverage",
        "effect": (
            "Send the live security coverage to OpenAEV again so it builds the coverage's own scenario, whose "
            "results flow back to OpenCTI; a new validation gate follows once the scenario is recorded on the case."
        ),
    },
    {
        "key": "B",
        "label": "Validate manually",
        "effect": "A person tests the threat outside OpenAEV and records the result on the case.",
    },
    {
        "key": "C",
        "label": "Reject and clean up",
        "effect": "No validation: turn the coverage's auto enrichment off, keep the Grouping.",
    },
)


_MAX_CONTEXT_CHARS = 800


def missing_line(package: Mapping[str, Any]) -> str:
    """The platform line of a card whose case has no scenario (pure)."""
    name = str(package.get("name") or "the threat package")
    return (
        f"{MISSING_LEAD} the security coverage of {name} was requested and OpenAEV built no scenario, so there is "
        "nothing to launch or review."
    )


def scenario_missing_ask(ask: Mapping[str, Any], package: Mapping[str, Any]) -> dict[str, Any]:
    """*ask* rewritten to the "Scenario missing" card (pure, idempotent): the agent's context with the platform line."""
    from app.services.decision_ask import full_context, lead_full_context

    out = dict(ask)
    out["question"] = MISSING_QUESTION
    out["options"] = [dict(option) for option in MISSING_OPTIONS]
    out["recommendation"] = "A"
    rest = full_context(out)
    if not has_lead(rest, MISSING_LEAD):
        out = lead_full_context(out, missing_line(package), rest, _MAX_CONTEXT_CHARS)
    return out
