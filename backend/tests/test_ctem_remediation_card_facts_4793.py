# SPDX-License-Identifier: Apache-2.0

"""The remediation decision card leads with the case facts, not the gate's plumbing (#4793).

- ``summary`` is required and bounded: a call without it, or over its room, is refused.
- The context opens with the severity and the summary; a waiting gate reads in plain
  words, never its level or fleet; the reference rate only when an option is priced.
- The work item description is the summary and the case link; the gate's internals
  only in a trailing references line.
- ``residual risk: <text>``; an unpriced option reads its facts first, ``not priced`` after.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app.services.ctem.cases import decision_notes
from app.services.ctem.decisions import remediation_decision as rd
from tests.test_ctem_case_tools import (
    _REMEDIATION_OPTIONS,
    SUMMARY,
    _remediation_env,
    env,  # noqa: F401 - fixture
)

# --- 1. the summary is required and bounded ---------------------------------


@pytest.mark.parametrize("value", [None, "", "   \n "])
def test_a_missing_summary_is_refused(value: object) -> None:
    with pytest.raises(rd.DecisionInputError, match="summary is required"):
        rd.case_summary(value)


def test_a_summary_over_its_room_is_refused_with_its_length() -> None:
    with pytest.raises(rd.DecisionInputError) as refused:
        rd.case_summary("w " * rd.SUMMARY_LIMIT)
    assert f"the card holds {rd.SUMMARY_LIMIT}" in str(refused.value)


def test_a_summary_holding_an_id_is_refused() -> None:
    with pytest.raises(rd.DecisionInputError, match="read by a person"):
        rd.case_summary(f"Seen on host {uuid.uuid4()}")


def test_a_summary_is_kept_whole_with_its_spaces_collapsed() -> None:
    assert rd.case_summary("  Seen by a passive scan,\n  confirmed by validation. ") == (
        "Seen by a passive scan, confirmed by validation."
    )


async def test_the_tool_refuses_a_call_without_summary_before_anything_is_written(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _remediation_env(monkeypatch, pin="wait", threshold=None)
    answer = await env.call(
        "decide_ctem_case_remediation", case_id=str(env.case.id), options=_REMEDIATION_OPTIONS, recommendation="A"
    )
    assert answer.startswith("Refused: summary is required") and answer.endswith("Nothing was changed.")
    assert created == [] and env.db.added == [] and env.db.commits == 0


def test_the_schema_requires_the_summary_within_its_room() -> None:
    from app.services.builtin_tools.ctem_cases import build_ctem_case_tools

    definitions, _executor = build_ctem_case_tools(user_id="u", agent_id="a")
    (tool,) = [d for d in definitions if d.name == "decide_ctem_case_remediation"]
    assert "summary" in tool.input_schema["required"]
    assert tool.input_schema["properties"]["summary"]["maxLength"] == rd.SUMMARY_LIMIT


# --- 2. the context: facts first, the wait in plain words, the rate last -----


def _priced_and_unpriced() -> list[rd.RemediationOption]:
    return rd.parse_options(
        [
            {
                "key": "A",
                "label": "Upgrade the browsers",
                "expected_loss_before": 1_000,
                "expected_loss_after": 100,
                "sources": {"expected_loss_before": "what-if", "expected_loss_after": "what-if"},
            },
            {"key": "B", "label": "Open a ticket instead"},
        ]
    )


def test_a_waiting_gate_reads_in_plain_words_never_its_level_or_fleet() -> None:
    options = rd.parse_options([{"key": "A", "label": "Upgrade"}, {"key": "B", "label": "Accept"}])
    decision = rd.decide(
        options, "A", gate_waits=True, gate_by="level full_gates, fleet CTEM loop", approval_threshold=None
    )
    assert "full_gates" in decision.reason and "full_gates" in decision.case_reason
    ask = rd.decision_ask(
        "Chrome", options, "A", figures=True, reason=decision.ask_reason, severity="P1", summary=SUMMARY
    )
    context = ask["context"]
    assert context.startswith(f"P1 case. {SUMMARY}")
    assert context.index(SUMMARY) < context.index(rd.GATE_WAITS_PLAIN)
    for plumbing in ("full_gates", "fleet", "level", "gate waits"):
        assert plumbing not in context.replace(rd.GATE_WAITS_PLAIN, ""), plumbing


def test_the_rate_line_only_when_an_option_is_priced_and_last_once() -> None:
    money = rd.figure_currency("USD", "EUR", None)
    assert money.line
    priced = rd.decision_ask(
        "Chrome",
        _priced_and_unpriced(),
        "A",
        figures=True,
        reason=rd.GATE_WAITS_PLAIN,
        summary=SUMMARY,
        currency=money.code,
        rate_line=money.line,
    )
    assert priced["context"].endswith(money.line) and priced["context"].count(money.line) == 1
    unpriced_options = rd.parse_options([{"key": "A", "label": "Upgrade"}, {"key": "B", "label": "Accept"}])
    unpriced = rd.decision_ask(
        "Chrome",
        unpriced_options,
        "A",
        figures=True,
        reason=rd.GATE_WAITS_PLAIN,
        summary=SUMMARY,
        currency=money.code,
        rate_line=money.line,
    )
    assert money.line not in unpriced["context"] and "reference rate" not in unpriced["context"]


# --- 3. the work item description --------------------------------------------


def test_the_description_is_the_summary_and_the_case_link_with_the_gate_in_references() -> None:
    case_id = uuid.uuid4()
    decision = rd.Decision(True, "the gate waits (level full_gates, fleet CTEM loop)", card_reason=rd.GATE_WAITS_PLAIN)
    url = f"https://xtm.example/ctem/cases/{case_id}"
    text = rd.decision_description(SUMMARY, url, case_id, decision)
    blocks = text.split("\n\n")
    assert blocks[0] == SUMMARY and blocks[1] == f"The case: {url}"
    assert (
        blocks[-1].startswith("References: ") and decision_notes.GATE_KEY in blocks[-1] and "full_gates" in blocks[-1]
    )
    head = "\n\n".join(blocks[:-1])
    assert (
        decision_notes.GATE_KEY not in head and "full_gates" not in head and str(case_id) not in head.replace(url, "")
    )


async def test_a_waiting_decision_files_the_facts_first(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _remediation_env(monkeypatch, pin="wait", threshold=None)
    body = json.loads(
        await env.call(
            "decide_ctem_case_remediation",
            case_id=str(env.case.id),
            summary=SUMMARY,
            options=_REMEDIATION_OPTIONS,
            recommendation="A",
        )
    )
    assert body["decided"] is False
    (item,) = created
    assert item["description"].startswith(SUMMARY)
    assert item["description"].splitlines()[-1].startswith("References: ")
    assert SUMMARY in item["ask"]["context"]
    assert "pin" not in item["ask"]["context"] and decision_notes.GATE_KEY not in item["ask"]["context"]


# --- 4. the effect line --------------------------------------------------------


def test_residual_risk_reads_with_its_separator() -> None:
    (option,) = rd.parse_options([{"key": "A", "label": "Upgrade", "residual_risk": "low"}])
    assert rd.option_effect(option, figures=False) == "residual risk: low"


def test_an_unpriced_option_reads_its_facts_first_and_not_priced_after() -> None:
    (option,) = rd.parse_options(
        [
            {
                "key": "A",
                "label": "Disable the portal",
                "residual_risk": "medium",
                "time_to_apply": "1 hour",
                "not_priced_reason": "no scenario on this asset",
            }
        ]
    )
    effect = rd.option_effect(option, figures=True, currency="EUR")
    assert effect == "residual risk: medium; time to apply 1 hour; not priced: no scenario on this asset"
