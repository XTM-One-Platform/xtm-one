# SPDX-License-Identifier: Apache-2.0

"""#6646: only a person's decision that chose this close lets an agent close a held case as not relevant.

Before, any answered ``ctem.`` gate lifted the hold of #6415: a fix chosen, a ticket opened, the very close refused,
an answer given before the threat was proven to apply. A check that proved the exposure held nothing either.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.assets import case_check_evidence as checks
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import not_relevant_hold, relevance_record
from app.services.ctem.scoping import case_relevance
from tests.test_ctem_case_tools import _Db, env  # noqa: F401

NOW = datetime(2026, 12, 25, 14, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
CARD = {
    "ctem.scoping.not_relevant": "ctem:scoping-not-relevant:",
    "ctem.remediation.decision": "ctem:remediation:",
    "ctem.mobilize": "ctem:f1:case-mobilize:",
    "ctem.close_without_retest": "ctem:close-without-retest:",
    "ctem.scoping-unread": "ctem:scoping-unread:",
}
SCOPING, REMEDIATION, MOBILIZE = "ctem.scoping.not_relevant", "ctem.remediation.decision", "ctem.mobilize"
APPROVE = {"option": "approve", "label": "Approve: not relevant"}
KEEP_OPEN = {"option": "keep_open", "label": "Keep open"}
REJECT = {"option": "reject", "label": "Reject: keep the case in analysis"}
CLOSE = {"option": "A", "label": "Close as not relevant now"}
UPGRADE = {"option": "upgrade", "label": "Upgrade to the fixed version"}
TICKET = {"option": "open_ticket", "label": "Open the ticket"}
WORDS = {"text": "leave it, this product is not used here"}
AFFECTED = {"score": 72, "bar": 50, "relevant": True}
UNSETTLED = {"score": 45, "bar": 50, "relevant": False, "below_bar_settled": False}
SETTLED = {**UNSETTLED, "below_bar_settled": True}


def _ago(hours: float) -> datetime:
    return NOW - timedelta(hours=hours)


class _Rows(list[Any]):
    def scalars(self) -> _Rows:
        return self

    def first(self) -> Any:
        return self[0] if self else None

    def scalar_one_or_none(self) -> Any:
        return self[0] if self else None


class _CaseDb(_Db):
    """The case tools' fake session, with the case's history and the decisions people answered."""

    def __init__(self, case_id: uuid.UUID) -> None:
        cast(Any, super()).__init__()
        self.case_id = case_id
        self.events: list[Any] = []
        self.items: dict[uuid.UUID, tuple[Any, Any]] = {}

    def event(self, kind: str, at: datetime, **kw: Any) -> None:
        base = {"reason": None, "evidence": None, "to_value": None, "from_value": None, "work_item_id": None}
        self.events.append(SimpleNamespace(**{**base, "id": uuid.uuid4(), "kind": kind, "at": at, **kw}))

    def scope(self, verdict: str, hours: float, figures: dict[str, Any] | None = None) -> None:
        self.event("note", _ago(hours), reason=f"Verdict scoping: {verdict}.")
        if figures is not None:
            self.event(
                case_relevance.RELEVANCE_KIND,
                _ago(hours),
                evidence=json.dumps(relevance_record.relevance_record(figures)),
            )

    def answer(self, gate: str, said: dict[str, Any], hours: float, *, by: str | None = PERSON, **extra: Any) -> str:
        """A person's answer on *gate* as the platform records it: the decision, and the gate event naming it."""
        item = SimpleNamespace(
            id=uuid.uuid4(), correlation_key=f"{CARD[gate]}{self.case_id}", payload={"answer": {**said, **extra}}
        )
        who = uuid.UUID(by) if by else None
        self.items[item.id] = (
            item,
            SimpleNamespace(status="answered", answered_by=who, answer=said, answered_at=_ago(hours)),
        )
        # The run that applies an answer may write its event later than the person gave it.
        self.event(
            "gate",
            _ago(0.01),
            from_value=gate,
            to_value="answered",
            evidence=said.get("option"),
            work_item_id=str(item.id),
        )
        return str(item.id)

    async def scalars(self, query: object) -> list[Any]:
        return list(self.events) if "ctem_case_events" in str(query) and " IN " in str(query) else []

    async def execute(self, query: object) -> Any:
        columns = getattr(query, "column_descriptions", None) or [{}]
        entity, name = getattr(columns[0].get("entity"), "__name__", ""), columns[0].get("name")
        if entity not in ("WorkItem", "Decision"):
            return await super().execute(query)
        given = list(cast(Any, query).compile().params.values())
        if name == "id":
            keys = {key for value in given if isinstance(value, list) for key in value}
            return _Rows(i for i, (item, _) in self.items.items() if item.correlation_key in keys)
        return _Rows(self.items[i][entity == "Decision"] for i in given if isinstance(i, uuid.UUID) and i in self.items)


@pytest.fixture
def held(env: Any) -> Any:  # noqa: F811
    """A case scoped proven affected five hours ago."""
    env.case.state = "analyzing"
    env.db = _CaseDb(env.case.id)
    env.db.scope("proven affected", 5, AFFECTED)
    return env


async def _close(world: Any, *, actor_kind: str = "agent", **kw: Any) -> Any:
    """The close through the store, as the tool writes it with no decision named."""
    return await store.update_case(
        cast(Any, world.db),
        world.case,
        actor="agent-1",
        actor_kind=actor_kind,
        state="resolved",
        resolution_kind="not_relevant",
        evidence="Not relevant.",
        now=NOW,
        **kw,
    )


async def _refused(world: Any, **kw: Any) -> str:
    with pytest.raises(rules.CaseRuleError) as refused:
        await _close(world, **kw)
    assert world.case.state == "analyzing" and not world.db.added
    return str(refused.value)


async def _tool(world: Any, decision: str, **kw: Any) -> str:
    args = {"state": "resolved", "resolution_kind": "not_relevant", "evidence": "Not relevant.", **kw}
    return str(await world.call("update_ctem_case", case_id=str(world.case.id), decision_item_id=decision, **args))


# 1. The card's own reading -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("option", "label"),
    [
        ("approve", "Approve: not relevant"),
        ("a", "Approve as not relevant"),
        ("a", "Confirm not relevant"),
        ("a", "Yes, not relevant"),
        ("a", "Not relevant to us"),
        ("a", "A. Confirm the verdict: not relevant"),
        ("a", "Yes, this threat is not relevant to us"),
        ("a", "Close as not relevant"),
        ("a", "Approve the close"),
        ("approve", "Approve"),
        ("approve", None),
        ("close_not_relevant", None),
        ("not_relevant", None),
        ("reject_and_close", "Not relevant, no action"),
        ("reject", "Reject and close as not relevant"),
        ("a", "Close as not relevant and keep watching the source"),
    ],
)
def test_the_scoping_card_reads_the_close_and_its_approval(option: str, label: str | None) -> None:
    assert rules.approves_not_relevant(option, label)


@pytest.mark.parametrize(
    ("option", "label"),
    [
        ("keep_open", "Keep open"),
        ("keep_open", None),
        ("reject", "Reject: keep the case in analysis"),
        ("a", "Reject: keep the case in analysis"),
        ("a", "Do not close"),
        ("approve", "Do not close"),
        ("approve", "Keep open"),
        ("close", "Keep it open for a scan"),
        ("keep_open", "Approve"),
        ("reject", None),
        ("a", "No, keep it"),
        ("a", "Not relevant enough, ask the owner"),
        ("a", "Not relevant to this host, ask the owner"),
        ("a", "Confirm not relevant with the owner"),
        ("a", "Yes, but test the exposure first"),
        ("a", "Approve: not relevant once the owner confirms"),
        ("a", "Relevant: validate it"),
        ("accept_risk", "Accept the risk"),
        ("", None),
    ],
)
def test_a_refusal_or_another_choice_is_never_the_close(option: str, label: str | None) -> None:
    assert not rules.approves_not_relevant(option, label)


def test_the_approval_is_read_on_the_scoping_card_alone() -> None:
    from app.services.ctem.cases.close_answers import reads_not_relevant

    assert reads_not_relevant(SCOPING, "a", "Approve: not relevant")
    assert not reads_not_relevant(REMEDIATION, "a", "Approve: not relevant")
    assert reads_not_relevant(REMEDIATION, "a", "Close as not relevant now")


# 2. The answer that lifts the hold ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gate", "said"),
    [
        (REMEDIATION, UPGRADE),
        (MOBILIZE, TICKET),
        (MOBILIZE, {"option": "decline", "label": "Decline"}),
        (SCOPING, KEEP_OPEN),
        (SCOPING, REJECT),
    ],
)
@pytest.mark.parametrize("hours", [1, 6])
async def test_another_answer_never_unlocks_the_close_and_is_named(
    held: Any, gate: str, said: dict[str, Any], hours: int
) -> None:
    item = held.db.answer(gate, said, hours)
    why = await _refused(held)
    assert "proven affected" in why and item in why and gate in why and said["label"] in why
    assert "accepted_risk with its decision_item_id" in why


@pytest.mark.parametrize("gate", [REMEDIATION, SCOPING])
async def test_words_nobody_passed_are_named_to_be_read(held: Any, gate: str) -> None:
    item = held.db.answer(gate, WORDS, 1)
    why = await _refused(held)
    assert "in their own words" in why and item in why and "decision_item_id" in why


@pytest.mark.parametrize("said", [APPROVE, CLOSE, {"option": "approve"}])
async def test_an_approval_on_the_scoping_card_closes(held: Any, said: dict[str, Any]) -> None:
    held.db.answer(SCOPING, said, 1)
    assert (await _close(held)).resolution_kind == "not_relevant"


async def test_a_close_chosen_on_another_gate_closes_until_a_newer_answer_there(held: Any) -> None:
    held.db.answer(REMEDIATION, CLOSE, 2)
    held.db.answer(MOBILIZE, TICKET, 1)
    newer = held.db.answer(REMEDIATION, UPGRADE, 0.5)
    assert newer in await _refused(held)
    del held.db.items[uuid.UUID(newer)]
    assert (await _close(held)).state == "resolved"


async def test_the_newest_answer_on_the_close_wins(held: Any) -> None:
    held.db.answer(SCOPING, APPROVE, 3)
    refused = held.db.answer(SCOPING, KEEP_OPEN, 2)
    assert refused in await _refused(held)
    held.db.answer(SCOPING, APPROVE, 1)
    assert (await _close(held)).state == "resolved"


async def test_the_answer_is_read_on_its_decision_item(held: Any) -> None:
    held.db.event("gate", _ago(1), from_value=SCOPING, to_value="answered", evidence="approve", reason=PERSON)
    held.db.event("gate", _ago(1), from_value=SCOPING, to_value="answered", work_item_id=str(uuid.uuid4()))
    held.db.answer(SCOPING, APPROVE, 1, by=None)
    held.db.answer(SCOPING, APPROVE, 1, actor="a component")
    held.db.answer(SCOPING, APPROVE, 1, not_applied="stale_evidence")
    assert "no decision of this case answered by a person" in await _refused(held)


async def test_the_store_reads_the_decision_itself(held: Any) -> None:
    assert "no decision of this case" in await _refused(held, decided_in_words_by=PERSON)


async def test_a_person_closes_it_themselves_whatever_was_answered(held: Any) -> None:
    held.db.answer(SCOPING, KEEP_OPEN, 1)
    held.case.validations = [{"result": "failed", "evidence_type": "exposure", "at": _ago(1).isoformat()}]
    assert (await _close(held, actor_kind="user")).resolution_kind == "not_relevant"


# 3. The facts the answer was given on --------------------------------------------------------------------------------


async def test_an_approval_older_than_the_verdict_is_refused_with_both_dates(held: Any) -> None:
    held.db.answer(SCOPING, APPROVE, 6)
    why = await _refused(held)
    assert "2026-12-25 08:00 UTC, before the scoping verdict of 2026-12-25 09:00 UTC" in why


@pytest.mark.parametrize("figures", [AFFECTED, None])
async def test_a_restated_verdict_keeps_the_approval(held: Any, figures: dict[str, Any] | None) -> None:
    """Stored after the answer, and again in the note of the very write that applies it."""
    held.db.answer(SCOPING, APPROVE, 3)
    held.db.scope("proven affected", 1, figures)
    note = "Verdict scoping: proven affected. Closed on the person's answer."
    assert (await _close(held, note=note, relevance=figures)).state == "resolved"


@pytest.mark.parametrize("figures", [{**AFFECTED, "score": 90}, {**AFFECTED, "bar": 60}])
async def test_a_new_score_or_bar_is_a_new_fact(held: Any, figures: dict[str, Any]) -> None:
    held.db.answer(SCOPING, APPROVE, 3)
    held.db.scope("proven affected", 2, None)
    held.db.scope("proven affected", 1, figures)
    assert "before the scoping verdict of 2026-12-25 13:00 UTC" in await _refused(held)


async def test_a_verdict_that_changed_after_the_answer_voids_it(env: Any) -> None:  # noqa: F811
    env.case.state, env.db = "analyzing", _CaseDb(env.case.id)
    env.db.scope("unproven", 5, UNSETTLED)
    env.db.answer(SCOPING, APPROVE, 3)
    assert "before the scoping verdict" in await _refused(
        env, note="Verdict scoping: proven affected.", relevance=dict(AFFECTED)
    )
    env.db.scope("proven affected", 1, AFFECTED)
    assert "before the scoping verdict" in await _refused(env)
    env.db.scope("unproven", 0.5, UNSETTLED)
    assert "13:30 UTC" in await _refused(env), "back to the first verdict is a change too"


@pytest.mark.parametrize("refused_since", [False, True])
async def test_a_close_applied_after_a_re_check_covers_its_facts(held: Any, refused_since: bool) -> None:
    """Given three hours ago, applied by the platform after the re-check: a refusal given in between is newer."""
    given = {"applied_after_recheck": _ago(1).isoformat(), "answered_at": _ago(3).isoformat()}
    held.db.answer(SCOPING, APPROVE, 0.9, **given)
    held.db.scope("proven affected", 1, {**AFFECTED, "score": 60})
    if refused_since:
        assert held.db.answer(SCOPING, KEEP_OPEN, 2) in await _refused(held)
    else:
        assert (await _close(held)).state == "resolved"


# 4. The decision an agent passes ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gate", "said"),
    [(SCOPING, APPROVE), (SCOPING, WORDS), (REMEDIATION, CLOSE), (REMEDIATION, WORDS), ("ctem.scoping-unread", CLOSE)],
)
async def test_a_passed_decision_closes_and_names_the_person(held: Any, gate: str, said: dict[str, Any]) -> None:
    item = held.db.answer(gate, said, 1)
    answer = await _tool(held, item)
    assert held.case.state == "resolved", answer
    (moved,) = [r for r in held.db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert f"on behalf of {PERSON}, decision {item}" in str(moved.evidence)


@pytest.mark.parametrize("said", [APPROVE, WORDS])
async def test_an_old_passed_decision_is_refused(held: Any, said: dict[str, Any]) -> None:
    item = held.db.answer(SCOPING, said, 6)
    why = await _tool(held, item)
    assert item in why and "before the scoping verdict" in why and held.case.state == "analyzing"


@pytest.mark.parametrize("gate", [SCOPING, REMEDIATION])
async def test_a_passed_decision_never_survives_a_newer_refusal(held: Any, gate: str) -> None:
    older = held.db.answer(gate, WORDS, 2)
    newer = held.db.answer(SCOPING, KEEP_OPEN, 1)
    why = await _tool(held, older)
    assert f"decision {older} was answered before" in why and newer in why and held.case.state == "analyzing"


async def test_a_passed_decision_that_is_not_the_close_lifts_nothing(held: Any) -> None:
    item = held.db.answer(REMEDIATION, UPGRADE, 1)
    held.db.answer(MOBILIZE, TICKET, 0.5)
    why = await _tool(held, item)
    assert item in why and UPGRADE["label"] in why and held.case.state == "analyzing"


async def test_a_settled_case_still_closes_whatever_was_answered(env: Any) -> None:  # noqa: F811
    env.case.state, env.db = "analyzing", _CaseDb(env.case.id)
    env.db.scope("unproven", 5, SETTLED)
    env.db.answer(MOBILIZE, TICKET, 1)
    env.db.answer(SCOPING, APPROVE, 6)
    assert (await _close(env)).state == "resolved"


# 5. A check that proved the exposure -------------------------------------------------------------------------------------


def _check(hours: float, **over: Any) -> dict[str, Any]:
    entry = {
        "provider": "openaev",
        "kind": "retest",
        "ref": "check-1",
        "result": "failed",
        "at": _ago(hours).isoformat(),
    }
    return {**entry, **over}


PROOFS = [
    {"evidence_type": "exposure"},
    {"evidence_type": "remediation"},
    {"kind": "rescan"},
    {"source_mode": "active"},
    {"conclusive": True},
    {"weakness": True},
]
NO_PROOF = [
    {"evidence_type": "validation"},
    {"evidence_type": "validation", "conclusive": True, "source_mode": "active"},
    {"evidence_type": "exposure", "conclusive": False},
    {"kind": "rescan", "conclusive": False},
    {"source_mode": "passive"},
    {},
    {"evidence_type": "exposure", "result": "pending"},
]


@pytest.fixture(params=[None, SETTLED], ids=["unscoped", "settled"])
def below(request: Any, env: Any) -> Any:  # noqa: F811
    """A case nothing in its scoping holds: never scoped, or settled below the bar."""
    env.case.state, env.db = "analyzing", _CaseDb(env.case.id)
    if request.param:
        env.db.scope("unproven", 5, request.param)
    return env


@pytest.mark.parametrize("entry", PROOFS)
async def test_a_failed_exposure_check_holds_the_close(below: Any, entry: dict[str, Any]) -> None:
    below.case.validations = [_check(2, **entry)]
    why = await _refused(below)
    assert "proved the exposure (openaev:check-1 failed)" in why and "no decision of this case" in why


@pytest.mark.parametrize("entry", NO_PROOF)
async def test_a_failed_test_or_an_unproven_check_holds_nothing(below: Any, entry: dict[str, Any]) -> None:
    below.case.validations = [_check(2, **entry)]
    assert (await _close(below)).state == "resolved"


@pytest.mark.parametrize("result", ["passed", "not_exposed"])
async def test_a_later_conclusive_pass_lifts_it(below: Any, result: str) -> None:
    below.case.validations = [_check(3, evidence_type="exposure"), _check(1, ref="check-2", result=result)]
    assert (await _close(below)).state == "resolved"


@pytest.mark.parametrize(
    "later",
    [
        {"result": "passed", "conclusive": False},
        {"result": "passed", "mitigation_only": True},
        {"result": "passed", "observed_at": _ago(9).isoformat()},
        {"result": "pending"},
        {"evidence_type": "validation"},
    ],
)
async def test_nothing_else_lifts_it(below: Any, later: dict[str, Any]) -> None:
    below.case.validations = [_check(3, evidence_type="exposure"), _check(1, ref="check-2", **later)]
    assert "proved the exposure" in await _refused(below)


async def test_a_person_who_knew_of_the_exposure_decides_it(below: Any) -> None:
    below.case.validations = [_check(2, evidence_type="exposure")]
    old = below.db.answer(SCOPING, APPROVE, 3)
    why = await _refused(below)
    assert old in why and "before the check that proved the exposure of 2026-12-25 12:00 UTC" in why
    below.db.answer(SCOPING, APPROVE, 1)
    assert (await _close(below)).state == "resolved"


async def test_the_same_failure_written_again_keeps_the_approval(below: Any) -> None:
    """The entry is refreshed, its event keeps the time the exposure was first proven."""
    below.case.validations = [_check(0.5, evidence_type="exposure")]
    below.db.event("validation", _ago(3), to_value="failed", evidence="openaev:check-1")
    below.db.answer(SCOPING, APPROVE, 2)
    assert (await _close(below)).state == "resolved"


def test_the_first_check_of_the_run_dates_the_exposure() -> None:
    first, second = _check(4, evidence_type="exposure"), _check(1, ref="check-2", kind="rescan")
    found = checks.open_exposure([_check(6, result="passed", ref="check-0"), first, second])
    assert found == [first, second]
    assert not_relevant_hold.exposure_since(found, []) == _ago(4)
    # The first check written again now comes last; its event still says when it was first recorded.
    again = [second, {**first, "at": _ago(0.5).isoformat()}]
    event = SimpleNamespace(kind="validation", at=_ago(4), to_value="failed", evidence="openaev:check-1")
    assert not_relevant_hold.exposure_since(checks.open_exposure(again), [event]) == _ago(4)
