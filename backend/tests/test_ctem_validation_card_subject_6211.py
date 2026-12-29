"""#6211: the partial-scenario validation card keeps the agent's subject and why-now first.

Golden card from the decision-card lab end-to-end before release 1.261218.2 (lab run
5cc78e5a-c889-4509-a0b8-310ceef400c8 at 12d5f728): a partial scenario (3 of 4 techniques playable), the security
system collector check in ERROR, option B declared read in the EDR. The platform replaced the agent's question with
its stock one, the agent's question became the subject, the why-now sentence was cut and the agent's next sentence
was glued onto the end of the "Partial scenario:" line; the partial-run sentence was said three times.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from app.services import decision_ask
from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_healthcheck as healthcheck
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.decision_ask import MAX_CONTEXT_CHARS, fit_sentences, lead_then_fit

_QUESTION = "Run the FortiOS SSL VPN emulation on the edge firewalls to prove the exposure is closed?"
_WHY_NOW = (
    "The FortiOS SSL VPN flaw was patched on the two edge firewalls yesterday, and this run confirms the fix holds "
    "before the case closes."
)
_SECOND = (
    "The OpenAEV security tool connection reports an error, so the detection results of a run may not be scored; "
    "option B reads the verdicts directly in the EDR instead."
)

_LAB_ASK: dict[str, Any] = {
    "question": _QUESTION,
    "context": f"{_WHY_NOW} {_SECOND}",
    "options": [
        {
            "key": "A",
            "label": "Run the full scenario on every target",
            "effect": "Plays the 3 playable techniques on the whole scenario target list now.",
        },
        {
            "key": "B",
            "label": "Run on the two edge firewalls and read the EDR",
            "effect": "Plays the scenario on fw-paris-01 and fw-lyon-01 only; verdicts are read directly in the EDR "
            "by the SOC team.",
        },
        {
            "key": "C",
            "label": "Repair the collector, then run once",
            "effect": "Nothing runs now. An OpenAEV administrator reconnects the security tool collector, then the "
            "scenario runs once.",
        },
    ],
    "recommendation": "A",
}
_PAYLOAD = {"verdict_source_by_option": {"B": "edr_direct"}}


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _partial() -> dict[str, Any]:
    db = _Db()
    scenario_mod.record_scenario(
        cast(Any, db),
        SimpleNamespace(id=uuid.uuid4()),
        {
            "scenario_id": "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
            "name": "FortiOS SSL VPN emulation",
            "url": "https://aev.example.com/admin/scenarios/3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
            "techniques_total": 4,
            "techniques_playable": 3,
        },
        actor="agent",
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    found = scenario_mod.scenario_of([row])
    assert found is not None
    return found


def _card() -> dict[str, Any]:
    out = scenario_mod.complete_ask(_LAB_ASK, _partial(), None, "FortiOS SSL VPN")
    return healthcheck.apply_errors(out, ["security_system_collector"], payload=_PAYLOAD)


def _lines(card: dict[str, Any]) -> list[str]:
    return [line for line in str(card["context"]).splitlines() if line.strip()]


def test_the_lab_card_leads_with_the_agent_question_then_its_why_now() -> None:
    card = _card()
    lines = _lines(card)
    assert card["question"] == scenario_mod.PARTIAL_QUESTION
    assert lines[0] == _QUESTION
    assert lines[1] == _WHY_NOW


def test_the_lab_card_keeps_its_exact_text() -> None:
    # Golden text (release insurance, Sam, 18 Dec 2026): any change of the composed card fails CI.
    card = _card()
    assert card["context"] == "\n".join(
        [
            _QUESTION,
            _WHY_NOW,
            "Run results at risk: the security system collector check failed in OpenAEV, so a run's results would "
            "come back unscored until an OpenAEV administrator repairs it.",
            "Results read outside OpenAEV: option B takes its results directly from the EDR, so they do not depend "
            "on this check.",
            "Partial scenario: 3 of 4 techniques are playable; 1 will not be tested: 1 without a payload.",
            _SECOND,
        ]
    )
    assert [o["key"] for o in card["options"]] == ["A", "B", "C", "D", "E", "F"]
    # Each launch effect stands alone and closes with the partial-run sentence once.
    for option in card["options"][:2]:
        assert str(option["effect"]).endswith(f"Not tested: 1 without a payload. {scenario_mod.PARTIAL_RUN}")


def test_every_platform_line_stands_alone() -> None:
    leads = card_leads.PLATFORM_LEADS
    for line in _lines(_card()):
        if line.startswith(leads):
            # A platform line holds no sentence of the agent's text.
            assert _SECOND not in line and _WHY_NOW not in line, line
    partial = next(line for line in _lines(_card()) if line.startswith(card_leads.PARTIAL_LEAD))
    assert partial.endswith("techniques are playable; 1 will not be tested: 1 without a payload.") or (
        partial.startswith(f"{card_leads.PARTIAL_LEAD} 3 of 4 techniques are playable") and partial.count(".") == 1
    ), partial


def test_no_sentence_is_said_twice_on_the_card() -> None:
    card = _card()
    context = str(card["context"])
    assert scenario_mod.PARTIAL_RUN not in context
    for option in card["options"]:
        assert str(option["effect"]).count(scenario_mod.PARTIAL_RUN) <= 1
    assert len(context) <= MAX_CONTEXT_CHARS


def test_the_agent_text_stays_whole_under_full_context() -> None:
    card = _card()
    full = str(card.get("context_full") or card["context"])
    assert _WHY_NOW in full and _SECOND in full
    assert healthcheck.apply_errors(card, ["security_system_collector"], payload=_PAYLOAD) == card


def test_a_cut_never_joins_a_line_onto_the_next() -> None:
    text = "Platform line one.\nAgent line with 2 figures.\nAnother agent line."
    kept = fit_sentences(text, 46, lambda s: any(c.isdigit() for c in s))
    assert "\n" in kept and ". Agent" not in kept
    assert lead_then_fit("Head.", text, 60, keep=lambda s: False).count("\n") >= 1


def test_split_subject_takes_the_why_now_after_a_question_only() -> None:
    subject, rest = decision_ask.split_subject(f"{_QUESTION}\n{_WHY_NOW} {_SECOND}")
    assert subject == f"{_QUESTION}\n{_WHY_NOW}"
    assert rest == _SECOND
    plain, left = decision_ask.split_subject(f"{_WHY_NOW} {_SECOND}")
    assert plain == _WHY_NOW and left == _SECOND
