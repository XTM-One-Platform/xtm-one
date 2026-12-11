# SPDX-License-Identifier: Apache-2.0
"""An all-filtered port check on a passive-only sighting: one card per intent, a derived control (#4636).

1. The follow-up decision offers ``close_not_exposed``; a person who chooses it decided the close, so the agent
   closes ``resolved`` + ``not_relevant`` with the scan as evidence and no ``ctem.close_without_retest`` card.
2. A free-text answer asking to close is recorded with that option: the case closes, no second gate.
3. With the profile's control field empty, a control derived from the inventory that answered makes an
   all-filtered scan a conclusive ``not_exposed``, named in the note.
4. A control that did not answer, derived or declared, is still a scanner egress fault (#4305 unchanged).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.agents import builtin_agents as ba
from app.models.ctem_case import CtemCase
from app.services import ctem_case_loop as loop
from app.services import ctem_cases as rules
from app.services import ctem_cases_store as store
from app.services import ctem_reachability_control as reach

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SCAN = "openaev one-off nmap -Pn -sT sim-42: 22/tcp filtered, 3389/tcp filtered"
INCONCLUSIVE = [{"result": "inconclusive", "provider": "openaev", "kind": "validation", "conclusive": False}]


def _gate(key: str, option: str, outcome: str = "answered") -> Any:
    return SimpleNamespace(kind="gate", from_value=key, to_value=outcome, evidence=option, reason="a person")


class _Rows(list[Any]):
    def all(self) -> list[Any]:
        return list(self)


class _Db:
    """Answers the case's gate events; keeps the rows added."""

    def __init__(self, gates: list[Any]) -> None:
        self.gates = gates
        self.added: list[Any] = []

    async def scalars(self, _query: Any) -> list[Any]:
        return list(self.gates)

    async def scalar(self, _query: Any) -> None:
        return None

    async def execute(self, _query: Any) -> Any:
        return SimpleNamespace(scalars=lambda: [], first=lambda: None, scalar_one_or_none=lambda: None)

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case() -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        state="waiting_decision",
        owner_user_id=None,
        due_at=None,
        validation_plan=True,
        validations=list(INCONCLUSIVE),
        resolution_kind=None,
        accepted_reason=None,
        accepted_until=None,
        state_since=None,
        trigger_path="surface_drift",
    )


@pytest.fixture
def closes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []

    async def _cancel(_db: Any, case: Any, **kw: Any) -> int:
        seen.append((case.id, kw["state"]))
        return 1

    monkeypatch.setattr(store, "cancel_on_close", _cancel)
    return seen


async def _close(db: _Db, case: Any, kind: str | None) -> Any:
    return await store.update_case(
        cast(Any, db),
        case,
        actor="agent-1",
        actor_kind="agent",
        state="resolved",
        resolution_kind=kind,
        evidence=SCAN,
        now=NOW,
    )


# --- Acceptance 1: the close option on the card ---------------------------------------------------


def test_the_rule_offers_the_close_option_after_an_all_filtered_check() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    assert "After an all-filtered active check on a passive-only sighting" in rule
    assert "close_not_exposed" in rule
    assert "'Expected: the host drops every probe, close as not exposed'" in rule
    assert "resolution_kind not_relevant, the scan as evidence" in rule
    assert "never a second ctem.close_without_retest card for the same intent" in rule


def test_the_close_option_is_read_by_key_or_label() -> None:
    assert rules.closes_on_word("close_not_exposed")
    assert rules.closes_on_word("Close not exposed")
    assert rules.closes_on_word("Expected: the host drops every probe, close as not exposed")
    assert not rules.closes_on_word("rerun_with_control")
    assert not rules.closes_on_word("reject_and_close")
    assert not rules.closes_on_word("")


async def test_a_close_option_on_the_validation_gate_counts_as_the_close_decision() -> None:
    db = _Db([_gate("ctem.validation.non_readonly", "close_not_exposed")])
    assert await store.close_without_retest_answered(cast(Any, db), uuid.uuid4()) is True


async def test_the_close_without_retest_gate_still_counts() -> None:
    db = _Db([_gate("ctem.close_without_retest", "")])
    assert await store.close_without_retest_answered(cast(Any, db), uuid.uuid4()) is True


@pytest.mark.parametrize(
    "gates",
    [
        [],
        [_gate("ctem.validation.non_readonly", "rerun_with_control")],
        [_gate("ctem.validation.non_readonly", "close_not_exposed", outcome="waited")],
    ],
)
async def test_no_close_answer_is_no_close_decision(gates: list[Any]) -> None:
    assert await store.close_without_retest_answered(cast(Any, _Db(gates)), uuid.uuid4()) is False


async def test_choosing_the_close_option_resolves_not_relevant_with_the_scan(closes: list[Any]) -> None:
    db, case = _Db([_gate("ctem.validation.non_readonly", "close_not_exposed")]), _case()
    await _close(db, case, rules.NOT_RELEVANT)
    assert (case.state, case.resolution_kind) == ("resolved", "not_relevant")
    assert closes == [(case.id, "resolved")]


async def test_the_close_option_also_lets_a_not_exposed_close_through_the_plan(closes: list[Any]) -> None:
    # Without a passing reference the plan refuses a fix close, unless a person chose the close.
    case = _case()
    with pytest.raises(rules.CaseRuleError, match="validation plan"):
        await _close(_Db([]), case, None)
    await _close(_Db([_gate("ctem.validation.non_readonly", "close_not_exposed")]), case, None)
    assert case.state == "resolved"


# --- Acceptance 2: a free-text close closes with no second gate -------------------------------------


def test_a_free_text_close_is_recorded_as_the_close_option() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    assert "answers in free text that the result is expected and asks to close" in rule
    assert "record the answer with gate option close_not_exposed and close" in rule


async def test_a_free_text_close_recorded_with_the_option_closes(closes: list[Any]) -> None:
    db, case = _Db([_gate("ctem.validation.non_readonly", "close_not_exposed")]), _case()
    await _close(db, case, rules.NOT_RELEVANT)
    gates = [e for e in db.added if getattr(e, "kind", None) == "gate"]
    assert case.state == "resolved" and not any(g.from_value == "ctem.close_without_retest" for g in gates)


# --- Acceptance 3: a control derived in the run, no profile setting ----------------------------------


def test_a_derived_control_carries_its_source_and_the_note_names_it() -> None:
    derived = reach.parse_control({"target": "app.example.com:443", "answered": True, "source": "inventory"})
    assert derived == {"target": "app.example.com:443", "answered": True, "source": "inventory"}
    assert reach.control_note(derived, "22/tcp filtered").startswith(
        "- Reachability control: app.example.com:443 answered (derived from the inventory)"
    )
    egress = reach.parse_control({"target": "scanner", "answered": True, "source": "egress_self_check"})
    assert "(scanner egress self-check)" in reach.control_note(cast(dict[str, Any], egress), "")
    with pytest.raises(reach.ControlError):
        reach.parse_control({"target": "x", "answered": True, "source": "guess"})


def test_the_rule_derives_the_control_and_never_recommends_a_new_setting() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    assert "validation_reachability_controls is an override, not a precondition" in rule
    assert "derive the control in the same run from your integrations" in rule
    assert "never an option that asks a person to declare a setting first" in rule


async def test_a_derived_inventory_control_that_answered_makes_all_filtered_not_exposed() -> None:
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        state="remediating",
        remediation_kind="close_exposure",
        validations=[],
    )
    control = reach.parse_control({"target": "app.example.com:443", "answered": True, "source": "inventory"})
    assert control is not None

    class _Session:
        def add(self, _row: object) -> None:
            return None

        async def flush(self) -> None:
            return None

        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalars=lambda: _Rows())

        def begin_nested(self) -> Any:
            class _Savepoint:
                async def __aenter__(self) -> Any:
                    return self

                async def __aexit__(self, *exc: Any) -> bool:
                    return False

            return _Savepoint()

    await loop.record_validation(
        cast(Any, _Session()),
        case,
        provider="openaev",
        kind="validation",
        ref="sim-42",
        result="not_exposed",
        conclusive=True,
        note=reach.control_note(control, "22/tcp filtered, 3389/tcp filtered"),
        now=NOW,
    )
    entry = case.validations[-1]
    assert entry["result"] == "not_exposed" and entry["conclusive"] is True
    assert "answered (derived from the inventory)" in entry["note"]
    assert case.state == "resolved"


# --- Acceptance 4: a control that did not answer is still a scanner egress fault (#4305) -------------


def test_a_dead_derived_control_is_still_an_egress_fault() -> None:
    import inspect

    from app.services.builtin_tools import ctem_cases as tools

    dead = reach.parse_control({"target": "app.example.com:443", "answered": False, "source": "inventory"})
    assert dead is not None and dead["answered"] is False
    source = inspect.getsource(tools)
    # Whatever its source, a control that did not answer returns before record_validation is reached;
    # a pending control (answered None, #4772) is recorded, never an egress fault.
    assert 'if checked is not None and checked["answered"] is False:' in source
    fault = source.index("reach.alert_scanner_egress")
    assert fault < source.index("await case_loop.record_validation(", fault - 2000)
