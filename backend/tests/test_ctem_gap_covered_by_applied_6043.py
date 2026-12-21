"""#6043: a desk detection gap respects a fix already approved at Mobilize or applied on its case.

1. The applied change records its techniques and asset scope; the view reads them back, old rows
   (no ``techniques`` in the evidence) from the ids its ``pushed`` text carries.
2. A ``no_rule`` gap of a technique and asset a deployed or approved change covers is covered: no card.
3. The race: a gap card filed just before the ``applied_change`` is settled once the change is recorded.
4. A Mobilize decision approved names the change before its deploy.
5. Two deployed changes on one technique and scope lead the validation card as an overlap to remove.
6. Defender refuses a rule that detects what an existing rule detects, whatever its title.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_cases_view as view_of
from app.services import work_item_case_decision_fold as fold

_NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def _applied(
    *,
    technique: Any = None,
    asset: str = "",
    pushed: str = "rule",
    kind: str = "detection_rule",
    at: datetime = _NOW,
    ids: list[str] | None = None,
) -> Any:
    detail: dict[str, Any] = {"ids": ids or ["784"], "rollback": "delete rule 784"}
    if technique:
        detail["techniques"] = technique
    if asset:
        detail["asset"] = asset
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind="applied_change",
        to_value=kind,
        from_value="defender",
        reason=pushed,
        evidence=json.dumps(detail),
        at=at,
    )


def test_techniques_in_reads_ids_once_upper_cased() -> None:
    assert view_of.techniques_in("t1221 then T1221 and T1059.001") == ["T1221", "T1059.001"]
    assert view_of.techniques_in(["T1003", None, "no id"]) == ["T1003"]
    assert view_of.techniques_in(None) == []


def test_applied_changes_read_old_rows_from_their_pushed_text() -> None:
    new = _applied(technique=["T1221"], asset="host-1")
    old = _applied(pushed="Office template injection rule (T1221) deployed", at=_NOW - timedelta(hours=1))
    none = _applied(pushed="a rule with no technique")
    other_kind = _applied(technique=["T1221"], kind="patch")

    changes = view_of.applied_detection_changes_of([new, old, none, other_kind])

    assert [c["techniques"] for c in changes] == [["T1221"], ["T1221"]]
    assert changes[0]["asset"] is None and changes[1]["asset"] == "host-1"
    assert changes[1]["ids"] == ["784"]


def test_covering_changes_match_technique_and_scope() -> None:
    tenant: dict[str, Any] = {"techniques": ["T1221"], "asset": None}
    on_host: dict[str, Any] = {"techniques": ["T1059"], "asset": "host-1"}
    changes = [tenant, on_host]

    assert view_of.covering_changes(changes, "T1221", "host-9") == [tenant]
    assert view_of.covering_changes(changes, "t1059.001 PowerShell", "HOST-1") == [on_host]
    assert view_of.covering_changes(changes, "T1059", "host-2") == []
    assert view_of.covering_changes(changes, "T1059") == [on_host]
    assert view_of.covering_changes(changes, "not a technique", "host-1") == []


def test_overlap_sentence_names_a_duplicate_to_remove() -> None:
    first = _applied(technique=["T1221"], at=_NOW - timedelta(hours=2))
    second = _applied(technique=["T1221"], at=_NOW, ids=["912"])

    line = view_of.overlap_sentence([first, second])

    # #6111: the changes are named and the removal is a pointer to its own decision; #6381: two distinct rules.
    assert line.startswith("Overlap: rule 784 and rule 912 on T1221 (tenant-wide): rule 912 duplicates rule 784")
    assert "not new coverage to validate" in line
    assert view_of.overlap_sentence([first]) == ""


def test_record_applied_change_writes_techniques_and_asset() -> None:
    from app.services import ctem_case_loop as loop

    added: list[Any] = []
    db: Any = SimpleNamespace(add=added.append)
    case: Any = SimpleNamespace(id=uuid.uuid4(), state="remediating", status=None)
    change = {
        "integration": "defender",
        "kind": "detection_rule",
        "pushed": "Office spawns a script host (T1221)",
        "ids": ["784"],
        "rollback": "delete rule 784",
        "asset": "host-1",
    }
    # The status move reads more of the case than this fake holds; the event is added before it.
    with contextlib.suppress(Exception):
        loop.record_applied_change(db, case, change, actor="agent", now=_NOW)
    event = next(e for e in added if getattr(e, "kind", "") == "applied_change")
    detail = json.loads(event.evidence)
    assert detail["techniques"] == ["T1221"] and detail["asset"] == "host-1"
    assert detail["ids"] == ["784"]


@pytest.mark.parametrize(
    ("option", "approved"),
    [("approve", True), ("done", True), ("approve_all", True), ("declined", False), ("", False)],
)
def test_mobilize_change_is_the_approved_answer_only(option: str, approved: bool) -> None:
    payload = {
        "technique": "T1221",
        "asset_id": "host-1",
        "approved_artefact": "Defender rule for template injection",
        "answer": {"option": option, "at": "2026-12-17T11:00:00Z"},
    }

    change = fold.mobilize_change(payload)

    assert (change is not None) is approved
    if change:
        assert change["kind"] == "approved" and change["techniques"] == ["T1221"] and change["asset"] == "host-1"


def test_mobilize_change_reads_techniques_from_its_artefact() -> None:
    payload = {"approved_artefact": "Rule T1221.001 on all hosts", "answer": {"option": "approve"}}

    change = fold.mobilize_change(payload)

    assert change is not None and change["techniques"] == ["T1221.001"] and change["asset"] is None


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    """Answers the open gap cards first, then the case events."""

    def __init__(self, cards: list[Any], events: list[Any]) -> None:
        self._answers = [cards, events]
        self.added: list[Any] = []

    async def execute(self, _query: Any) -> _Rows:
        return _Rows(self._answers.pop(0) if self._answers else [])

    def add(self, row: Any) -> None:
        self.added.append(row)


def _card(case_id: uuid.UUID, technique: str = "T1221", asset: str = "host-1", **extra: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=f"openaev:detection-desk:gap:{case_id}:{asset}:{technique}:no_rule",
        status="open",
        needs_human=True,
        ask={"question": "Deploy the drafted detection rule?"},
        payload={"root_cause": "no_rule", "technique": technique, "asset_id": asset, **extra},
        result=None,
        claimed_by_run_id=None,
        completed_at=None,
        blocked_reason=None,
    )


def _gap_event(asset: str, technique: str, at: datetime) -> Any:
    return SimpleNamespace(
        kind=view_of.DETECTION_GAP_KIND,
        from_value=f"{asset}:{technique}:no_rule",
        to_value="no_rule",
        reason="Deploy the drafted rule.",
        evidence=json.dumps({"technique": technique}),
        at=at,
    )


@pytest.mark.asyncio
async def test_race_gap_card_filed_before_the_applied_change_is_settled() -> None:
    case_id = uuid.uuid4()
    card = _card(case_id)
    gap = _gap_event("host-1", "T1221", _NOW - timedelta(seconds=30))
    applied = _applied(technique=["T1221"], at=_NOW)
    db = _Db([card], [gap, applied])

    closed = await fold.settle_gaps_covered_by_applied(db, case_id, now=_NOW)

    assert closed == [card]
    assert card.status == "cancelled"
    assert "#6043" in card.result and "no second rule" in card.result
    answers = [r for r in db.added if str(getattr(r, "to_value", "")).startswith("answered:")]
    assert [a.to_value for a in answers] == [f"answered:{view_of.COVERED_OUTCOME}"]
    assert answers[0].from_value == "host-1:T1221:no_rule"


@pytest.mark.asyncio
async def test_gap_card_of_another_technique_or_host_stays_open() -> None:
    case_id = uuid.uuid4()
    other_technique = _card(case_id, technique="T1059")
    other_host = _card(case_id, asset="host-2")
    applied = _applied(technique=["T1221"], asset="host-1", at=_NOW)
    db = _Db([other_technique, other_host], [applied])

    closed = await fold.settle_gaps_covered_by_applied(db, case_id, now=_NOW)

    assert closed == []
    assert other_technique.status == "open" and other_host.status == "open"


@pytest.mark.asyncio
async def test_a_card_in_hand_is_left_to_its_run() -> None:
    case_id = uuid.uuid4()
    card = _card(case_id, answer={"option": "done"})
    db = _Db([card], [_applied(technique=["T1221"])])

    assert await fold.settle_gaps_covered_by_applied(db, case_id, now=_NOW) == []
    assert card.status == "open"


@pytest.mark.asyncio
async def test_a_fix_card_is_settled_only_when_each_technique_is_covered() -> None:
    case_id = uuid.uuid4()
    card = _card(case_id, techniques=["T1221", "T1059"])
    db = _Db([card], [_applied(technique=["T1221"])])

    assert await fold.settle_gaps_covered_by_applied(db, case_id, now=_NOW) == []
    assert card.status == "open"


def test_detection_gap_after_applied_change_is_covered_in_the_view() -> None:
    """The answer the tool writes (``answered:covered``) reads as the gap's answer on the case."""
    gap = _gap_event("host-1", "T1221", _NOW)
    answered: Any = SimpleNamespace(
        kind=view_of.DETECTION_GAP_KIND,
        from_value="host-1:T1221:no_rule",
        to_value=f"answered:{view_of.COVERED_OUTCOME}",
        reason="covered by a deployed detection rule",
        evidence=None,
        at=_NOW + timedelta(seconds=1),
    )

    gaps = view_of.detection_gaps_of([gap, answered])

    assert gaps[0]["answer"]["outcome"] == "covered"


def test_defender_duplicate_by_query_or_technique_and_targets() -> None:
    from app.integrations.providers.defender import _rule_duplicate_problems

    existing = {
        "id": "784",
        "displayName": "Office spawns a script host",
        "queryCondition": {
            "queryText": 'DeviceProcessEvents\n| where InitiatingProcessFileName =~ "winword.exe"  // office\n'
            '| where FileName in~ ("wscript.exe")'
        },
        "detectionAction": {"alertTemplate": {"title": "Template injection", "mitreTechniques": ["T1221"]}},
    }
    same_query = (
        'DeviceProcessEvents | where InitiatingProcessFileName =~ "winword.exe" | where FileName in~ ("wscript.exe")'
    )
    same_targets = (
        'DeviceProcessEvents | where FileName in~ ("wscript.exe") | where InitiatingProcessFileName =~ "winword.exe"'
    )
    different = 'DeviceProcessEvents | where FileName =~ "mshta.exe"'

    assert "rule 784" in _rule_duplicate_problems([existing], same_query, [])[0]
    assert "T1221" in _rule_duplicate_problems([existing], same_targets, ["t1221"])[0]
    assert _rule_duplicate_problems([existing], same_targets, ["T1059"]) == []
    assert _rule_duplicate_problems([existing], different, ["T1221"]) == []


def test_defender_duplicate_keeps_a_double_slash_inside_a_literal() -> None:
    """A ``//`` in a quoted URL is not a comment: two rules differing after the scheme are distinct."""
    from app.integrations.providers.defender import _query_shape, _rule_duplicate_problems

    first = 'DeviceNetworkEvents | where RemoteUrl == "http://a.example" | where RemotePort == 80'
    second = 'DeviceNetworkEvents | where RemoteUrl == "http://b.example" | where RemotePort == 80'
    existing = {"id": "901", "displayName": "a", "queryCondition": {"queryText": first}}

    assert _rule_duplicate_problems([existing], second, []) == []
    text, _table, literals = _query_shape(first + "  // trailing comment")
    assert "remoteport == 80" in text and "trailing comment" not in text
    assert literals == frozenset({"http://a.example"})
    assert _query_shape("T | where A == 'x\\'//y' // c")[0] == "t | where a == 'x\\'//y'"
