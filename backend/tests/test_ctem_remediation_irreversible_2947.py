"""An irreversible remediation option, or one with owner preconditions, waits for a person (#2947).

``services/ctem/decisions/remediation_decision.py``: the expected-loss policy measures the
case, never the nature of the action. An option that archives, decommissions or
deletes (declared ``irreversible`` by the agent; a label saying so without the
flag is refused with its fix, #3024) or that carries
``preconditions`` waits whatever the approval threshold, a ``run`` pin or a
pre-approved runbook; only the Full autonomous level lets it through, and the
preconditions are still written on the case note and the ticket.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.ctem.cases import decision_notes
from app.services.ctem.decisions import remediation_decision as rd
from app.services.ctem.ticketing import ticketing as tk

ARCHIVE = {
    "key": "A",
    "label": "Archive the repository",
    "not_priced_reason": "no scenario holds it",
    "irreversible": True,
}
TICKET = {"key": "B", "label": "Open a ticket to restore the pipeline check"}


def _decide(options: list[dict], *, level: str | None = "low", threshold: float | None = 1_000_000.0, **kw):
    return rd.decide(
        rd.parse_options(options),
        options[0]["key"],
        gate_waits=False,
        gate_by=kw.pop("gate_by", "pin run"),
        approval_threshold=threshold,
        level=level,
        **kw,
    )


def test_an_irreversible_option_under_the_threshold_with_a_run_pin_waits() -> None:
    decision = _decide([{**ARCHIVE, "irreversible": True}, TICKET])
    assert decision.waits and not decision.chosen
    assert "reopening the case does not undo it" in decision.case_reason
    assert "threshold" not in decision.case_reason


def test_an_archive_label_without_the_flag_is_refused_never_flagged_in_the_agent_s_place() -> None:
    for label in ("Archive the repository", "Decommission the host", "Delete the stale bucket"):
        with pytest.raises(rd.DecisionInputError, match="does not declare irreversible") as exc:
            rd.parse_options([{"key": "A", "label": label}])
        assert "The option itself is allowed" in str(exc.value)
        (declared,) = rd.parse_options([{"key": "A", "label": label, "irreversible": True}])
        assert declared.irreversible and declared.needs_person, label
    (plain,) = rd.parse_options([TICKET])
    assert not plain.irreversible and not plain.needs_person
    assert _decide([ARCHIVE, TICKET]).waits


def test_preconditions_with_no_threshold_wait_and_the_card_names_them() -> None:
    options = [{**TICKET, "preconditions": ["check for secrets"]}, ARCHIVE]
    decision = _decide(options, threshold=None)
    assert decision.waits and "preconditions" in decision.reason
    ask = rd.decision_ask("Pipeline check off", rd.parse_options(options), "B", figures=False, reason=decision.reason)
    effect = next(o["effect"] for o in ask["options"] if o["key"] == "B")
    assert "before applying: check for secrets" in effect


def test_a_preapproved_runbook_does_not_lift_the_wait() -> None:
    option = {**ARCHIVE, "runbook": "archive-repo", "preapproved": True}
    assert _decide([option, TICKET]).waits


def test_full_autonomous_decides_by_policy_and_still_writes_the_precondition() -> None:
    options = [{**ARCHIVE, "preconditions": ["check no secrets are left"]}, TICKET]
    decision = _decide(options, level="autonomous", threshold=None, gate_by="level autonomous")
    assert not decision.waits and decision.chosen == "A"
    note = rd.outcome_note(decision, rd.parse_options(options))
    assert "**Before applying:** check no secrets are left" in note
    assert decision_notes.preconditions_of_note(note) == ["check no secrets are left"]


def test_an_unknown_level_fails_closed() -> None:
    assert _decide([{**ARCHIVE, "irreversible": True}, TICKET], level=None).waits


def test_a_reversible_option_keeps_the_policy() -> None:
    decision = _decide([TICKET, ARCHIVE], threshold=None)
    assert not decision.waits and decision.chosen == "B"
    assert decision_notes.preconditions_of_note(rd.outcome_note(decision, rd.parse_options([TICKET, ARCHIVE]))) == []


def test_a_waiting_gate_still_wins() -> None:
    options = rd.parse_options([{**ARCHIVE, "irreversible": True}])
    decision = rd.decide(options, "A", gate_waits=True, gate_by="level full_gates", approval_threshold=None)
    assert decision.waits and decision.reason == "the gate waits (level full_gates)"


@pytest.mark.parametrize(
    "preconditions, needle",
    [
        (["x" * (rd.PRECONDITION_LIMIT + 1)], "the card holds"),
        (["check secrets of 3f2504e0-4f89-11d3-9a0c-0305e82c3301"], "plain words"),
        (["one", "two", "three", "four"], "at most"),
        ("not a list", None),
        ({"a": "b"}, "list of plain sentences"),
    ],
)
def test_parse_options_checks_the_preconditions(preconditions, needle) -> None:
    item = {**TICKET, "preconditions": preconditions}
    if needle is None:
        (option,) = rd.parse_options([item])
        assert option.preconditions == ("not a list",)
        return
    with pytest.raises(rd.DecisionInputError, match=needle):
        rd.parse_options([item])


def test_the_ticket_opens_with_the_preconditions() -> None:
    case = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        title="Pipeline check off",
        severity="P2",
        sla_due_at=None,
        remediation_kind="restore_control",
        fixed_version=None,
        trigger_path="control_decay",
        keys=["restore_control:asset/repo"],
    )
    sync = SimpleNamespace(priority_map={}, due_date_from_sla=False, labels=[], record_type="")
    draft = tk.draft_of(case, sync, preconditions=["check no secrets are left"], provider="jira")
    lines = draft.description.splitlines()
    # #5541, #5688: one ticket format; the preconditions follow the fix line under Steps, in words.
    at = lines.index("**Before applying** (required by the organization): check no secrets are left")
    assert lines[at - 2] == "**Fix:** Restore the control"
    assert lines[at - 4] == tk.STEPS_SECTION_HEADING
    assert "restore_control" not in draft.description and "control_decay" not in draft.description
    assert "**Trigger:** Control decay" in lines[0]
    assert "Before applying" not in tk.draft_of(case, sync, provider="jira").description
