# SPDX-License-Identifier: Apache-2.0

"""#6601: a close without its re-test follows the fleet's level or a person's newest answer, never an agent's word.

Before, the guard asked only whether the ``ctem.close_without_retest`` card was answered: "Test the untested
techniques first" opened the close for good, while a level that lets the gate run alone never took effect and the
close a person chose on another card was refused.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.builtin_tools import ctem_cases as tools_module
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import close_answers
from tests.test_ctem_case_tools import _Db, env  # noqa: F401

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
GATE = "ctem.close_without_retest"
VALIDATION = "ctem.validation.non_readonly"
CARD = {GATE: "ctem:close-without-retest:", VALIDATION: "ctem:validation:"}
GAPS = {"option": "close_with_gaps", "label": "Close the case with the gaps written on it"}
TEST_MORE = {"option": "test_more", "label": "Test the untested techniques first"}
WORDS = {"text": "no, test first"}
INCONCLUSIVE = {"result": "passed", "provider": "openaev", "kind": "retest", "conclusive": False}
FAILED = {"result": "failed", "provider": "openaev", "kind": "retest"}
AUTO = {"key": GATE, "outcome": "passed_automatically", "by": "level low"}


class _Rows(list[Any]):
    def scalars(self) -> _Rows:
        return self

    def all(self) -> _Rows:
        return self

    def first(self) -> Any:
        return self[0] if self else None

    def scalar_one_or_none(self) -> Any:
        return self[0] if self else None


class _CloseDb(_Db):
    """The case tools' fake session, with the case's gate answers and the decision items behind them."""

    def __init__(self, case_id: uuid.UUID) -> None:
        cast(Any, super()).__init__()
        self.case_id = case_id
        self.events: list[Any] = []
        self.items: dict[uuid.UUID, tuple[Any, Any]] = {}
        self.open_keys: list[str] = []

    def answer(self, gate: str, said: dict[str, Any], *, hours_ago: int = 1, on_history: bool = True, **kw: Any) -> str:
        """A person's answer on *gate*, as the platform records it: the decision, and the option key on the event."""
        at = NOW - timedelta(hours=hours_ago)
        item = SimpleNamespace(
            id=uuid.uuid4(), correlation_key=f"{CARD[gate]}{self.case_id}", payload={"answer": {**said, **kw}}
        )
        decision = SimpleNamespace(status="answered", answered_by=uuid.UUID(PERSON), answer=said, answered_at=at)
        self.items[item.id] = (item, decision)
        if on_history:
            self.event(gate, said.get("option", ""), hours_ago=hours_ago, work_item_id=str(item.id))
        return str(item.id)

    def event(self, gate: str, option: str, *, hours_ago: int = 1, work_item_id: str | None = None) -> None:
        self.events.append(
            SimpleNamespace(
                kind="gate",
                from_value=gate,
                to_value="answered",
                evidence=option or None,
                reason=PERSON,
                at=NOW - timedelta(hours=hours_ago),
                work_item_id=work_item_id,
            )
        )

    async def scalars(self, query: object) -> list[Any]:
        return list(self.events) if "ctem_case_events.to_value =" in str(query) else []

    async def execute(self, query: object) -> Any:
        columns = getattr(query, "column_descriptions", None) or [{}]
        entity, name = getattr(columns[0].get("entity"), "__name__", ""), columns[0].get("name")
        if entity == "WorkItem" and name == "id":
            return _Rows(i for i, (item, _) in self.items.items() if item.correlation_key.startswith(CARD[GATE]))
        if entity == "WorkItem" and name == "correlation_key":
            return _Rows(self.open_keys)
        if entity in ("WorkItem", "Decision"):
            named = [v for v in cast(Any, query).compile().params.values() if isinstance(v, uuid.UUID)]
            return _Rows(self.items[i][entity == "Decision"] for i in named if i in self.items)
        return await super().execute(query)


@pytest.fixture
def loop(env: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    """A case with a plan and an inconclusive newest validation, owned by a fleet whose level a test sets."""
    from app.services import fleet_autonomy, fleet_runs
    from app.services.ctem.cases import case_routing as ctem_case_routing

    env.case.state, env.case.remediation_kind = "validating", "manual"
    env.case.validation_plan, env.case.validations = True, [dict(INCONCLUSIVE)]
    env.db = _CloseDb(env.case.id)
    env.level, env.pin, env.fleet = "full_gates", None, "fleet-1"

    async def owner(_db: object, _case: object) -> dict[str, Any]:
        return {"slug": "ctem-loop", "name": "CTEM loop", "fleet_id": env.fleet}

    async def autonomy(_db: object, _fleet: object) -> tuple[str, list[dict[str, Any]]]:
        return env.level, [{"key": GATE, "impact": "high", **({"pin": env.pin} if env.pin else {})}]

    async def homes(_db: object, _agents: object) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(ctem_case_routing, "owner_view", owner)
    monkeypatch.setattr(fleet_autonomy, "fleet_autonomy_for_run", autonomy)
    monkeypatch.setattr(fleet_runs, "home_fleet_defaults_of", homes)
    return env


async def _close(loop: Any, **kw: Any) -> str:
    args = {"state": "resolved", "evidence": "partial run, gaps written", **kw}
    return str(await loop.call("update_ctem_case", case_id=str(loop.case.id), **args))


def _written(loop: Any, kind: str) -> list[Any]:
    return [r for r in loop.db.added if isinstance(r, CtemCaseEvent) and r.kind == kind]


def _refused(loop: Any, said: str, *named: str) -> None:
    assert said.startswith("Refused"), said
    for text in named:
        assert text in said, said
    assert loop.case.state == "validating" and not loop.db.added and loop.db.commits == 0


# 1. The level decides ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("gate", [None, AUTO, {**AUTO, "by": "Jane"}])
@pytest.mark.parametrize("validations", [[INCONCLUSIVE], [], [FAILED, {**INCONCLUSIVE, "result": "pending"}]])
@pytest.mark.parametrize("level", ["low", "autonomous"])
async def test_a_level_that_runs_the_gate_closes_in_one_call_and_is_named(
    loop: Any, level: str, validations: list[Any], gate: dict[str, Any] | None
) -> None:
    loop.level, loop.case.validations = level, [dict(v) for v in validations]
    said = await _close(loop, **({"gate": gate} if gate else {}))
    assert loop.case.state == "resolved", said
    (passed,) = _written(loop, "gate")
    by = f"level {level}, fleet CTEM loop"
    assert (passed.from_value, passed.to_value, passed.reason) == (GATE, "passed_automatically", by)
    assert f"closed without a re-test by {by}" in _written(loop, "state")[0].evidence


@pytest.mark.parametrize(
    ("level", "pin", "by"),
    [("full_gates", None, "level full_gates"), ("medium", None, "level medium"), ("low", "wait", "pin wait")],
)
@pytest.mark.parametrize("state", ["resolved", ""])
async def test_an_agent_never_passes_a_gate_that_waits(
    loop: Any, level: str, pin: str | None, by: str, state: str
) -> None:
    loop.level, loop.pin = level, pin
    _refused(loop, await _close(loop, state=state, gate=AUTO), "did not pass automatically", by, "CTEM loop")


async def test_a_close_with_no_gate_says_why_the_level_does_not_close_it(loop: Any) -> None:
    _refused(loop, await _close(loop), "validation plan", "level full_gates, fleet CTEM loop", "file its decision")


async def test_a_run_pin_closes_at_full_human_gates(loop: Any) -> None:
    loop.pin = "run"
    await _close(loop, gate=AUTO)
    assert loop.case.state == "resolved"
    assert _written(loop, "gate")[0].reason == "pin run, fleet CTEM loop"


async def test_a_case_no_fleet_owns_waits(loop: Any) -> None:
    loop.level, loop.fleet = "low", None
    _refused(loop, await _close(loop, gate=AUTO), "no owning fleet resolved")


async def test_a_failed_newest_validation_is_a_persons_close(loop: Any) -> None:
    loop.level, loop.case.validations = "low", [dict(INCONCLUSIVE), dict(FAILED)]
    _refused(loop, await _close(loop, gate=AUTO), "newest validation failed")
    _refused(loop, await _close(loop), "newest validation failed")


async def test_a_close_card_still_waiting_holds_the_level(loop: Any) -> None:
    loop.level, loop.db.open_keys = "low", [f"{CARD[GATE]}{loop.case.id}"]
    _refused(loop, await _close(loop, gate=AUTO), "still waits for a person")
    _refused(loop, await _close(loop), "still waits for a person")
    loop.db.open_keys = [f"ctem:mobilize:{loop.case.id}"]
    await _close(loop, gate=AUTO)
    assert loop.case.state == "resolved", "another decision of the case is not a close card"


@pytest.mark.parametrize("gate", [None, AUTO])
async def test_the_level_never_mitigates(loop: Any, gate: dict[str, Any] | None) -> None:
    loop.level = "autonomous"
    _refused(loop, await _close(loop, state="mitigated_watching", **({"gate": gate} if gate else {})))


async def test_the_level_never_closes_a_case_still_in_scoping(loop: Any) -> None:
    loop.level, loop.case.state = "low", "analyzing"
    said = await _close(loop)
    assert "still in discovery or scoping" in said and loop.case.state == "analyzing" and not loop.db.added


async def test_a_control_decay_case_follows_the_same_rule(loop: Any) -> None:
    loop.case.validation_plan, loop.case.trigger_path, loop.case.validations = False, rules.CONTROL_DECAY_PATH, []
    _refused(loop, await _close(loop), "control_decay", "level full_gates")
    loop.level = "low"
    await _close(loop)
    assert loop.case.state == "resolved" and _written(loop, "gate")[0].to_value == "passed_automatically"


# 2. A person's newest answer decides, read from its decision ------------------------------------------------------


@pytest.mark.parametrize("on_history", [True, False])
@pytest.mark.parametrize("gate", [None, AUTO])
async def test_a_person_who_declined_the_close_beats_the_level(
    loop: Any, gate: dict[str, Any] | None, on_history: bool
) -> None:
    loop.level = "autonomous"
    item = loop.db.answer(GATE, TEST_MORE, on_history=on_history)
    extra = {"gate": gate} if gate else {}
    _refused(loop, await _close(loop, **extra), TEST_MORE["label"], "until a person chooses the close")
    _refused(loop, await _close(loop, decision_item_id=item, **extra), TEST_MORE["label"])


@pytest.mark.parametrize(
    "said",
    [
        GAPS,
        {"option": "a", "label": "Close the case"},
        {"option": "approve", "label": "Approve the close"},
        {"option": "approve", "label": "Approve"},
        {"option": "b", "label": "Yes, close the case"},
    ],
)
async def test_a_chosen_close_on_the_card_closes_at_full_human_gates(loop: Any, said: dict[str, Any]) -> None:
    loop.db.answer(GATE, said)
    answer = await _close(loop)
    assert loop.case.state == "resolved", answer
    assert not _written(loop, "gate"), "the person closed it, not the level"


async def test_the_newest_answer_wins_both_ways(loop: Any) -> None:
    loop.db.answer(GATE, GAPS, hours_ago=5)
    loop.db.answer(GATE, TEST_MORE, hours_ago=2)
    _refused(loop, await _close(loop), TEST_MORE["label"])
    loop.db.answer(VALIDATION, {"option": "close_not_exposed", "label": "Close as not exposed"}, hours_ago=1)
    await _close(loop)
    assert loop.case.state == "resolved"


async def test_an_older_close_on_another_gate_never_survives_a_later_test_first(loop: Any) -> None:
    loop.db.answer(VALIDATION, {"option": "close_not_exposed", "label": "Close as not exposed"}, hours_ago=5)
    older = loop.db.answer(VALIDATION, GAPS, hours_ago=4)
    loop.db.answer(GATE, TEST_MORE, hours_ago=2)
    _refused(loop, await _close(loop), TEST_MORE["label"])
    _refused(loop, await _close(loop, decision_item_id=older), "was answered before", TEST_MORE["label"])


async def test_a_close_an_agent_wrote_never_lifts_what_a_person_declined(loop: Any) -> None:
    loop.level = "low"
    loop.db.answer(GATE, TEST_MORE, hours_ago=2)
    loop.db.event(GATE, "close", hours_ago=1)
    _refused(loop, await _close(loop), TEST_MORE["label"])


@pytest.mark.parametrize("level", ["full_gates", "low"])
async def test_words_close_only_through_the_decision_the_agent_read(loop: Any, level: str) -> None:
    loop.level = level
    item = loop.db.answer(GATE, WORDS)
    _refused(loop, await _close(loop), "in their own words", "decision_item_id", item)
    await _close(loop, decision_item_id=item)
    assert loop.case.state == "resolved"
    assert f"on behalf of {PERSON}, decision {item}" in _written(loop, "state")[0].evidence


async def test_an_answer_held_for_a_joined_signal_is_no_decision(loop: Any) -> None:
    loop.db.answer(GATE, GAPS, on_history=False, not_applied="stale_evidence")
    _refused(loop, await _close(loop), "level full_gates")


# 3. The close chosen on another card ------------------------------------------------------------------------------


async def test_the_close_chosen_on_another_card_closes_with_no_second_card(loop: Any) -> None:
    item = loop.db.answer(VALIDATION, GAPS)
    await _close(loop, decision_item_id=item)
    assert loop.case.state == "resolved" and loop.case.resolution_kind == "closed_by_decision"
    evidence = _written(loop, "state")[0].evidence
    assert evidence.startswith("partial run") and f"on behalf of {PERSON}, decision {item}" in evidence


async def test_a_chosen_close_never_stands_for_the_retest_of_a_mitigated_case(loop: Any) -> None:
    item = loop.db.answer(VALIDATION, GAPS)
    _refused(loop, await _close(loop, state="mitigated_watching", decision_item_id=item), "passing validation")


# 4. The approval is read on the close card alone --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("option", "label", "closes"),
    [
        ("approve", None, True),
        ("a", "Approve the close", True),
        ("a", "Confirm the close", True),
        ("a", "A. Accept and close", True),
        ("a", "Yes, close the case", True),
        ("a", "Proceed without the re-test", True),
        ("close_with_gaps", None, True),
        ("approve", "Approve one more test", False),
        ("accept_risk", "Accept the risk", False),
        ("a", "Yes, but test the untested techniques first, then close", False),
        ("a", "Approve the close once patched", False),
        ("approve", "Do not close yet", False),
        ("test_more", "Test the untested techniques first", False),
        ("keep_open", "Keep the case open", False),
        ("", None, False),
    ],
)
def test_an_approval_on_the_close_card_is_the_close(option: str, label: str | None, closes: bool) -> None:
    assert rules.approves_close(option, label) is closes


def test_an_approval_is_still_no_close_on_another_card() -> None:
    assert not rules.chooses_close("approve", "Approve the close")


def test_the_gate_is_the_catalog_one() -> None:
    from app.agents.builtin_fleet_docs import CTEM_GATE_KEYS

    assert close_answers.GATE in CTEM_GATE_KEYS


# 5. The recorded reason ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["manual", "migrate_cryptography", None])
def test_a_partial_run_names_its_coverage_and_no_version(kind: str | None) -> None:
    note = "partial scenario: 3 of 9 techniques played"
    said = tools_module._inconclusive_why(kind, "validation", partial_run=True, partial_note=note)
    assert "only part of the threat" in said and note in said and "every technique" in said
    for text in (said, tools_module._inconclusive_why(kind, "validation"), tools_module._inconclusive_why(kind, None)):
        assert "patch" not in text and "version" not in text


@pytest.mark.parametrize(
    ("kind", "said"), [("manual", "only part of the threat"), ("patch", "a patch or upgrade case")]
)
async def test_the_tool_answers_the_reason_of_the_cases_own_remediation(loop: Any, kind: str, said: str) -> None:
    loop.case.remediation_kind = kind
    body = json.loads(
        await loop.call(
            "record_ctem_case_validation",
            case_id=str(loop.case.id),
            provider="openaev",
            ref="simulation-1",
            result="passed",
            evidence_type="validation",
            conclusive=True,
            not_tested=["T1003"],
        )
    )
    assert said in body["inconclusive"]
    assert ("patch" in body["inconclusive"]) is (kind == "patch")


@pytest.mark.parametrize("kind", ["patch", "upgrade"])
def test_a_version_case_keeps_its_sentence(kind: str) -> None:
    said = tools_module._inconclusive_why(kind, "validation", partial_run=True, partial_note="3 of 9")
    assert "a patch or upgrade case resolves only on remediation evidence" in said
    assert "proving the fixed version" in tools_module._inconclusive_why(kind, None)


def test_a_protocol_mismatch_keeps_its_reason() -> None:
    said = tools_module._inconclusive_why("close_exposure", "validation", protocol_mismatch=True)
    assert "over their own protocol" in said and "patch" not in said
