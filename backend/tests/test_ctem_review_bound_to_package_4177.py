"""The analyst review approval is bound to the package it approved (#4177).

A ``ctem.analyst_review`` decision filed for draft A was answered after the loop
had rebuilt the package in draft B; the answer was written as the person's and
B's live Grouping was recorded on the case. The review gate events now carry
the package they were filed for (``threat_package.package_ref`` in ``issue``):

- an ``answered`` write is refused once the case's package is not the one its
  decision was filed for; refiling the review for the new package is accepted;
- a decision still waiting keeps waiting for its person when the level is
  lowered (``passed_automatically`` refused on the same package); a pass by the
  level for the NEW package is accepted, written by the level, never the person;
- ``verify_package`` records a live Grouping page only for the Grouping (and the
  draft) the approved review names;
- an unchanged package is approved and publishes as before.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import review_gate, threat_package
from app.services.ctem.decisions import decision_retarget as retarget
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.validation import threat_package_live as package_live
from app.services.fleet_autonomy import fleet_autonomy_block

REVIEW = "ctem.analyst_review"
GROUPING_A = "8a3e2f10-4c5d-4b6e-9f70-1a2b3c4d5e6f"
GROUPING_B = "1b2c3d4e-5f60-4718-8293-a4b5c6d7e8f9"
DRAFT_A = "7c6b5a49-3829-4176-a5b4-c3d2e1f0a9b8"
DRAFT_B = "2d3e4f50-6172-4839-94a5-b6c7d8e9f0a1"
BASE = "https://cti.example.test/dashboard"
T0 = datetime(2026, 12, 8, 7, 0, tzinfo=UTC)


def _draft(grouping: str, draft: str) -> dict[str, Any]:
    return {"grouping_id": grouping, "name": "CVE-2026-1234", "url": f"{BASE}/data/import/draft/{draft}"}


def _live(grouping: str) -> dict[str, Any]:
    return {"grouping_id": grouping, "name": "CVE-2026-1234", "url": f"{BASE}/analyses/groupings/{grouping}"}


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case() -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Exposure of portal", state="analyzing")


def _package_event(case: CtemCase, package: dict[str, Any], minutes: int) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="threat_package",
        at=T0 + timedelta(minutes=minutes),
        to_value=package["grouping_id"],
        reason=package["name"],
        evidence=package["url"],
    )


def _gate(case: CtemCase, outcome: str, minutes: int, *, by: str = "", option: str = "", package: Any = None) -> Any:
    """One review gate written through ``record_gate``, as update_ctem_case writes it."""
    db = _Db()
    threat_package.record_gate(
        cast(Any, db),
        case,
        key=REVIEW,
        outcome=outcome,
        by=by,
        option=option,
        now=T0 + timedelta(minutes=minutes),
        package=package,
    )
    return next(r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate")


def _filed_for_a(case: CtemCase) -> list[CtemCaseEvent]:
    """Draft A recorded, its review filed and waiting (the level at filing gates it)."""
    a = _draft(GROUPING_A, DRAFT_A)
    return [
        _package_event(case, a, 0),
        _gate(case, "waited", 1, by="full_gates", package=threat_package.package_ref(a)),
    ]


def test_the_waited_gate_records_the_package_it_was_filed_for() -> None:
    case = _case()
    events = _filed_for_a(case)
    assert events[-1].issue == f"package:{GROUPING_A}@{DRAFT_A}"
    # The STIX id names the same Grouping.
    assert threat_package.same_package(
        events[-1].issue, {**_draft(GROUPING_A, DRAFT_A), "grouping_id": f"grouping--{GROUPING_A}"}
    )
    # Any other gate keeps no package.
    db = _Db()
    threat_package.record_gate(
        cast(Any, db), case, key="ctem.remediation.decision", outcome="waited", package="package:x"
    )
    assert next(r for r in db.added if r.kind == "gate").issue is None


def test_package_replaced_answer_and_live_grouping_refused_refile_accepted() -> None:
    """Acceptance 1: filed for draft A, the package then replaced by draft B."""
    case = _case()
    b = _draft(GROUPING_B, DRAFT_B)
    events = [*_filed_for_a(case), _package_event(case, b, 5)]
    answer = {"key": REVIEW, "outcome": "answered", "by": "Alice", "option": "approve"}
    refusal = threat_package.review_package_refusal(events, answer, b)
    assert refusal and "filed for another threat package" in refusal and "never under the person's name" in refusal
    # The answer and B's live Grouping in the same call: refused too.
    assert threat_package.review_package_refusal(events, answer, _live(GROUPING_B))
    # Refiling the review for B is accepted and bound to B.
    refile = {"key": REVIEW, "outcome": "waited", "by": "full_gates"}
    assert threat_package.review_package_refusal(events, refile, b) is None
    assert threat_package.gate_package_ref(events, refile, b) == f"package:{GROUPING_B}@{DRAFT_B}"


def test_same_grouping_rebuilt_in_another_draft_is_another_package() -> None:
    case = _case()
    rebuilt = _draft(GROUPING_A, DRAFT_B)
    events = [*_filed_for_a(case), _package_event(case, rebuilt, 5)]
    answer = {"key": REVIEW, "outcome": "answered", "by": "Alice", "option": "approve"}
    assert threat_package.review_package_refusal(events, answer, rebuilt)
    # Even when the answer is written with the live page, which carries no draft.
    assert threat_package.review_package_refusal(events, answer, _live(GROUPING_A))


@pytest.mark.asyncio
async def test_live_grouping_of_another_package_refused_by_verify_package(monkeypatch: pytest.MonkeyPatch) -> None:
    async def placed(db: Any, user_id: str, grouping_id: str, *, draft_first: bool = False) -> Any:
        return package_live.Placement(package_live.LIVE, "https://cti.example.test")

    monkeypatch.setattr(package_live, "grouping_placement", placed)
    case = _case()
    a = _draft(GROUPING_A, DRAFT_A)
    approved = [
        *_filed_for_a(case),
        _gate(case, "answered", 3, by="Alice", option="approve", package=threat_package.package_ref(a)),
    ]
    bound = view_of.approved_package(approved)
    assert bound == f"package:{GROUPING_A}@{DRAFT_A}"
    review = review_gate.review_outcome(approved)
    # B's live Grouping is not the approved package.
    with pytest.raises(rules.CaseRuleError, match="covers only the package it was filed for"):
        await package_live.verify_package(cast(Any, None), "u-1", _live(GROUPING_B), review, approved=bound, previous=a)
    # A's Grouping validated from another draft than the approved one: refused.
    with pytest.raises(rules.CaseRuleError, match=f"draft {DRAFT_B}"):
        await package_live.verify_package(
            cast(Any, None), "u-1", _live(GROUPING_A), review, approved=bound, previous=_draft(GROUPING_A, DRAFT_B)
        )


def test_level_lowered_between_filing_and_answer() -> None:
    """Acceptance 2: same as 1 with the level lowered to medium after the filing."""
    case = _case()
    b = _draft(GROUPING_B, DRAFT_B)
    a = _draft(GROUPING_A, DRAFT_A)
    # Package unchanged: the waiting decision keeps waiting for its person, the new level does not pass it.
    passed = {"key": REVIEW, "outcome": "passed_automatically", "by": "level medium"}
    refusal = threat_package.review_package_refusal(_filed_for_a(case), passed, a)
    assert refusal and "keeps waiting for its person" in refusal
    # Package replaced: the person's answer is refused, a pass by the level for B is accepted.
    events = [*_filed_for_a(case), _package_event(case, b, 5)]
    answer = {"key": REVIEW, "outcome": "answered", "by": "Alice", "option": "approve"}
    assert threat_package.review_package_refusal(events, answer, b)
    assert threat_package.review_package_refusal(events, passed, b) is None
    gate = _gate(
        case, "passed_automatically", 6, by="level medium", package=threat_package.gate_package_ref(events, passed, b)
    )
    shown = [*events, gate]
    assert review_gate.review_outcome(shown) == review_gate.REVIEW_APPROVED
    assert view_of.approved_package(shown) == f"package:{GROUPING_B}@{DRAFT_B}"
    # Shown as automatic, by the level, never with the person's name.
    assert gate.to_value == "passed_automatically" and gate.reason == "level medium"
    assert "Alice" not in (gate.reason or "")


@pytest.mark.asyncio
async def test_unchanged_package_is_approved_and_publishes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance 3: the approve answer on the package filed for is recorded, its live Grouping kept."""

    async def placed(db: Any, user_id: str, grouping_id: str, *, draft_first: bool = False) -> Any:
        return package_live.Placement(package_live.LIVE, "https://cti.example.test")

    monkeypatch.setattr(package_live, "grouping_placement", placed)
    case = _case()
    a = _draft(GROUPING_A, DRAFT_A)
    events = _filed_for_a(case)
    answer = {"key": REVIEW, "outcome": "answered", "by": "Alice", "option": "approve"}
    assert threat_package.review_package_refusal(events, answer, a) is None
    # The answer written with A's live page in the same call is accepted too, bound to draft A.
    assert threat_package.review_package_refusal(events, answer, _live(GROUPING_A)) is None
    ref = threat_package.gate_package_ref(events, answer, _live(GROUPING_A))
    assert ref == f"package:{GROUPING_A}@{DRAFT_A}"
    approved = [*events, _gate(case, "answered", 3, by="Alice", option="approve", package=ref)]
    live = _live(GROUPING_A)
    checked = await package_live.verify_package(
        cast(Any, None),
        "u-1",
        live,
        review_gate.review_outcome(approved),
        approved=view_of.approved_package(approved),
        previous=a,
    )
    assert checked == live


def test_gates_filed_before_the_binding_keep_the_former_rule() -> None:
    case = _case()
    a = _draft(GROUPING_A, DRAFT_A)
    old = [_package_event(case, a, 0), _gate(case, "waited", 1, by="full_gates")]
    assert old[-1].issue is None
    answer = {"key": REVIEW, "outcome": "answered", "by": "Alice", "option": "approve"}
    assert threat_package.review_package_refusal(old, answer, _draft(GROUPING_B, DRAFT_B)) is None
    passed = {"key": REVIEW, "outcome": "passed_automatically", "by": "level medium"}
    assert threat_package.review_package_refusal(old, passed, a) is None
    # Another gate is never read for a package.
    assert (
        threat_package.review_package_refusal(old, {"key": "ctem.remediation.decision", "outcome": "answered"}, None)
        is None
    )


def test_the_history_never_names_the_package_reference_as_a_member() -> None:
    case = _case()
    row = _filed_for_a(case)[-1]
    view = view_of.ViewerView(issues={}, unavailable=set(), signals=set(), opencti=True)
    served = view_of._event(row, view)
    assert served["issue"] is None and served["package"] == row.issue
    hidden = view_of._event(row, view_of.ViewerView(issues={}, unavailable=set(), signals=set(), opencti=False))
    assert hidden["package"] is None


@pytest.mark.asyncio
async def test_the_review_decision_payload_carries_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case()
    a = _draft(GROUPING_A, DRAFT_A)

    async def events_of(db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {case.id: [_package_event(case, a, 0)]}

    from app.services.ctem.scoping import case_history

    monkeypatch.setattr(case_history, "events_of", events_of)
    filed = await retarget.with_filed_for_package(None, f"ctem:review:{case.id}", {"x": 1})
    assert filed == {"x": 1, "filed_for_package": f"package:{GROUPING_A}@{DRAFT_A}"}
    # Another decision, or a payload that already names its package, is returned as given.
    assert await retarget.with_filed_for_package(None, f"ctem:validation:{case.id}", {"x": 1}) == {"x": 1}
    kept = {"filed_for_package": "package:other"}
    assert await retarget.with_filed_for_package(None, f"ctem:review:{case.id}", kept) is kept


def test_the_autonomy_block_says_the_level_at_filing_wins() -> None:
    for enforced in (False, True):
        block = fleet_autonomy_block("medium", [], enforced=enforced)
        assert "A decision already waiting keeps waiting for its person when this level changes" in block
        assert "a new level applies to the decisions filed after the change" in block
    assert "an answer never covers what changed since" in fleet_autonomy_block("medium", [])


def test_the_gate_answered_prompt_never_applies_an_answer_to_a_changed_package() -> None:
    from app.agents.builtin_agents import CTEM_F2_GATE_ASSIGNMENT

    prompt = " ".join(str(CTEM_F2_GATE_ASSIGNMENT.get("prompt") or "").split())
    assert "applies only to the package it was filed for" in prompt
    assert "never apply the earlier answer and never write it as the person's" in prompt
    assert "passed_automatically by the level for the new package" in prompt
