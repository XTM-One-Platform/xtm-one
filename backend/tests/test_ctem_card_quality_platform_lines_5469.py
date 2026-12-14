"""CTEM decision cards: the acronym check reads what the agent wrote, never the platform's lines (#5469).

A partial or not-playable validation scenario puts a platform line at the top
of the card's context (``Partial scenario:`` / ``Scenario not playable:``) that
carries the recorded incompatible reasons word for word (``SNMP/TFTP
configuration dump``). ``refuse_low_quality`` read that composed context and
refused the agent's card for an acronym it never wrote, blaming
``ask.context``. And when the 800-character fit dropped the agent's own
definition (``... network operating system (IOS)``) from the composed card, the
acronym the platform line held was refused even though the agent spelled it
out. The check now reads the agent's written ask without platform lines, and a
definition in the written ask or its full context counts.
"""

from __future__ import annotations

import uuid

import pytest

from app.services import ctem_validation_scenario as vs
from app.services.ctem_card_quality import refuse_low_quality
from app.services.decision_ask import lead_full_context

KEY = f"ctem:validation:{uuid.uuid4()}"

WRITTEN = {
    "question": "Do we run the validation scenario on the edge routers?",
    "context": "Three techniques match the routers the case covers; the scenario tests the ones it can reach.",
    "options": [
        {"key": "approve", "label": "Run the validation now", "effect": "The scenario runs on the routers today."},
        {"key": "do_not_run", "label": "Do not run it", "effect": "Nothing runs; the case stays open."},
    ],
    "recommendation": "approve",
}


def _composed(head: str, written: dict) -> dict:
    return lead_full_context(dict(written), head, str(written.get("context") or ""), 800)


def _partial(reason: str) -> str:
    return f"{vs.PARTIAL_LEAD} 2 of 3 techniques are playable; 1 will not be tested: {reason}. {vs.PARTIAL_RUN}"


def _not_playable(reason: str) -> str:
    return f"{vs.NOT_PLAYABLE_LEAD} 3 of 3 techniques have no payload; 3 not runnable: {reason}."


@pytest.mark.parametrize(
    "head", [_partial("SNMP/TFTP configuration dump"), _not_playable("SNMP/TFTP configuration dump")]
)
def test_an_acronym_in_the_platform_line_never_refuses_the_agent_card(head: str) -> None:
    composed = _composed(head, WRITTEN)
    assert "SNMP" in composed["context"]
    refuse_low_quality(KEY, composed, written=WRITTEN)


def test_the_composed_context_alone_with_a_partial_lead_is_not_refused() -> None:
    # The unit acceptance of the issue: the partial line is a platform line even without the written ask.
    refuse_low_quality(KEY, _composed(_partial("SNMP/TFTP configuration dump"), WRITTEN))


@pytest.mark.parametrize(
    "head", [_partial("SNMP/TFTP configuration dump"), _not_playable("SNMP/TFTP configuration dump")]
)
def test_an_acronym_the_agent_wrote_stays_refused_and_its_sentence_is_quoted(head: str) -> None:
    written = {**WRITTEN, "context": "The SNMP service answers on the routers. The scenario tests the reachable ones."}
    with pytest.raises(ValueError, match=r"ask\.context uses 'SNMP'.*The SNMP service answers on the routers\."):
        refuse_low_quality(KEY, _composed(head, written), written=written)
    with pytest.raises(ValueError, match=r"ask\.context uses 'SNMP'"):
        refuse_low_quality(KEY, written)


def test_the_agent_definition_counts_when_the_fit_drops_it_from_the_card() -> None:
    head = _partial("Cisco IOS edge exploit")
    filler = " ".join(f"Router {n} sits behind the perimeter and answers on its management address." for n in range(12))
    written = {**WRITTEN, "context": f"{filler} The routers run Cisco's network operating system (IOS)."}
    composed = _composed(head, written)
    assert "(IOS)" not in composed["context"] and "IOS" in composed["context"]
    refuse_low_quality(KEY, composed, written=written)
    # On update the written ask is the one checked: accepted the same way.
    refuse_low_quality(KEY, written)


def test_a_card_filed_again_with_the_platform_line_copied_is_checked_on_the_agent_text_only() -> None:
    copied = {**WRITTEN, "context": f"{_partial('SNMP/TFTP configuration dump')}\n{WRITTEN['context']}"}
    refuse_low_quality(KEY, copied)
