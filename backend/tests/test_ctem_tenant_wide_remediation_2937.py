"""A policy decision never writes a tenant-wide OpenCRQ rating nor closes a control_decay case unproven (#2937).

- ``services/ctem/decisions/remediation_decision.py``: an option whose effect reaches past
  the case (``tenant_wide``, declared by the agent) waits for a person whatever
  the pin and the approval threshold; a label recording a control capability in
  OpenCRQ without the flag is refused with its fix, never flagged in the
  agent's place and never forbidden (#3024).
- ``services/ctem/cases/cases.py`` ``check_transition``: an agent resolves a
  ``control_decay`` case only on a passing validation reference or an answered
  ``ctem.close_without_retest``; a person's own move and ``not_relevant`` stay.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.agents import builtin_agents as ba
from app.services.ctem.cases import cases as cc
from app.services.ctem.decisions import remediation_decision as rd

NOW = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)
SOURCES = {"expected_loss_before": "what-if control recorded", "expected_loss_after": "what-if control recorded"}


def _options(**first: object) -> list[rd.RemediationOption]:
    return rd.parse_options(
        [
            {
                "key": "A",
                "label": "Record the CI control in OpenCRQ",
                "expected_loss_before": 1700,
                "expected_loss_after": 400,
                "sources": SOURCES,
                "tenant_wide": True,
                **first,
            },
            {"key": "B", "label": "Run the validation scenario on the asset", "not_priced_reason": "no what-if"},
        ]
    )


def test_a_capability_write_waits_under_the_threshold_and_a_run_pin() -> None:
    options = _options()
    assert options[0].tenant_wide
    decision = rd.decide(options, "A", gate_waits=False, gate_by="pin run", approval_threshold=10_000)
    assert decision.waits and decision.chosen == ""
    assert "beyond this case" in decision.reason


def test_a_capability_write_waits_with_no_threshold() -> None:
    decision = rd.decide(_options(), "A", gate_waits=False, gate_by="level low", approval_threshold=None)
    assert decision.waits


def test_the_flag_set_by_the_agent_waits_too() -> None:
    options = _options(label="Raise the control strength to L2", tenant_wide=True)
    assert rd.decide(options, "A", gate_waits=False, gate_by="pin run", approval_threshold=None).waits


@pytest.mark.parametrize(
    ("label", "wide"),
    [
        ("Record the control in OpenCRQ", True),
        ("Rate the capability in OpenCRQ at L1", True),
        ("Record the control on the case's scope in OpenCRQ", False),
        ("Run the validation scenario on the asset", False),
    ],
)
def test_the_label_names_a_capability_write(label: str, wide: bool) -> None:
    assert rd.names_capability_write(label) is wide


def test_a_capability_write_label_without_the_flag_is_refused_with_its_fix() -> None:
    with pytest.raises(rd.DecisionInputError, match="declare tenant_wide") as exc:
        _options(tenant_wide=False)
    assert "The option itself is allowed" in str(exc.value)
    # Never set in the agent's place: a label naming the case's scope stays case-bounded.
    (scoped,) = rd.parse_options([{"key": "A", "label": "Record the control on the case's scope in OpenCRQ"}])
    assert not scoped.tenant_wide


def test_a_case_bounded_option_keeps_today_s_policy() -> None:
    decision = rd.decide(_options(), "B", gate_waits=False, gate_by="pin run", approval_threshold=None)
    assert not decision.waits and decision.chosen == "B"


def test_the_card_says_the_option_applies_beyond_the_case() -> None:
    options = _options()
    ask = rd.decision_ask("CI control", options, "A", figures=True, reason="it waits")
    effect = next(o["effect"] for o in ask["options"] if o["key"] == "A")
    assert "applies beyond this case" in effect


def _resolve(**kw: object) -> None:
    base: dict[str, object] = {
        "current": "remediating",
        "target": "resolved",
        "actor_kind": "agent",
        "owner_user_id": None,
        "evidence": "two CI workflow files exist",
        "now": NOW,
        "trigger_path": "control_decay",
    }
    base.update(kw)
    cc.check_transition(**base)  # type: ignore[arg-type]


def test_an_agent_cannot_resolve_a_control_decay_case_on_declared_evidence() -> None:
    with pytest.raises(cc.CaseRuleError, match="control_decay"):
        _resolve()


def test_a_passing_validation_resolves_it() -> None:
    _resolve(validations=[{"result": "passed"}])


def test_an_answered_close_without_retest_resolves_it() -> None:
    _resolve(close_without_retest_answered=True)


def test_a_person_and_not_relevant_keep_their_way() -> None:
    _resolve(actor_kind="user")
    _resolve(resolution_kind="not_relevant")


def test_another_trigger_path_is_unchanged() -> None:
    _resolve(trigger_path="new_vulnerability")


def test_the_seeded_text_no_longer_resolves_on_approval() -> None:
    from pathlib import Path

    persona = (
        Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"
    ).read_text(encoding="utf-8")
    assert "on approval record it and resolve the case" not in persona
    assert "tenant_wide" in persona and "ctem.close_without_retest" in persona
    assert "tenant_wide" in ba.CTEM_CONTROL_DECAY_RECONCILE
