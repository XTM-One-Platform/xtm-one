"""#6111: the overlap lead files the removal it asks for, and names each overlap group once.

1. Overlap groups are deduplicated by membership: a pair sharing four techniques is one group.
2. The sentence names the changes and which one duplicates which, and points to the removal decision.
3. Each duplicate change is one ``ctem.production_change`` decision, created once and joined after.
4. No card of the case folds into that decision; a scoped gate still gets no lead (#6101, unchanged).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_cases_view as view_of
from app.services import ctem_overlap_removal as removal
from app.services import work_item_case_decision_fold as fold

_NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
_FOUR = ["T1070.004", "T1110.004", "T1133", "T1486"]


def _applied(techniques: list[str], ids: list[str], at: datetime, rollback: str = "delete it") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind="applied_change",
        to_value="detection_rule",
        from_value="defender",
        reason="rule pushed",
        evidence=json.dumps({"ids": ids, "rollback": rollback, "techniques": techniques}),
        at=at,
    )


def _pair() -> list[Any]:
    return [
        _applied(_FOUR, ["784"], _NOW - timedelta(hours=2), "delete rule 784"),
        _applied(_FOUR, ["912"], _NOW, "delete rule 912"),
    ]


def test_a_pair_on_four_techniques_is_one_group() -> None:
    changes = view_of.applied_detection_changes_of(_pair())

    groups = view_of.overlap_groups(changes)

    assert len(groups) == 1
    assert groups[0]["techniques"] == _FOUR and groups[0]["scope"] is None
    assert len(view_of.overlapping_changes(changes)) == 1


def test_a_third_change_on_two_techniques_is_a_second_group_and_one_more_duplicate() -> None:
    events = [*_pair(), _applied(["T1070.004", "T1110.004"], ["1001"], _NOW + timedelta(hours=1))]
    changes = view_of.applied_detection_changes_of(events)

    groups = view_of.overlap_groups(changes)
    duplicates = view_of.overlap_duplicates(changes)

    assert sorted(len(g["changes"]) for g in groups) == [2, 3]
    assert [d["newer"]["ids"] for d in duplicates] == [["912"], ["1001"]]
    assert all(d["first"]["ids"] == ["784"] for d in duplicates)


def test_the_sentence_names_the_changes_and_points_to_the_removal() -> None:
    events = _pair()
    line = view_of.overlap_sentence(events, {str(events[1].id): view_of.REMOVAL_OPEN})

    assert line.startswith("Overlap: rule 784 and rule 912 on T1070.004, T1110.004, T1133, T1486 (tenant-wide)")
    assert "rule 912 duplicates rule 784" in line
    assert "removal of rule 912 is tracked as its own production change" in line
    assert line.count("on T1070.004") == 1
    assert "The newer one" not in line and "No production change is filed" not in line


def test_the_sentence_claims_a_tracked_removal_only_when_its_decision_exists() -> None:
    events = _pair()

    unfiled = view_of.overlap_sentence(events)
    decided = view_of.overlap_sentence(events, {str(events[1].id): view_of.REMOVAL_DECIDED})

    assert "tracked" not in unfiled
    assert "No production change is filed yet to remove rule 912: remove it through one." in unfiled
    assert "tracked" not in decided and "rule 912 was already answered" in decided


def test_a_partial_duplicate_is_not_recommended_for_removal() -> None:
    events = [
        _applied(["T1070.004"], ["784"], _NOW - timedelta(hours=2)),
        _applied(["T1070.004", "T1486"], ["912"], _NOW),
    ]
    changes = view_of.applied_detection_changes_of(events)
    duplicate = view_of.overlap_duplicates(changes)[0]

    ask, _title, description = removal.removal_ask(duplicate, changes, "Case")

    assert duplicate["uncovered"] == ["T1486"]
    assert ask["recommendation"] == removal.KEEP_BOTH
    assert "keeps the coverage" not in ask["context"] and "drops the detection of T1486" in ask["context"]
    assert "T1486 is no longer detected" in ask["options"][0]["effect"]
    assert "Partial duplicate" in description
    assert "rule 912 (it alone covers T1486)" in view_of.overlap_sentence(events)


def test_a_full_duplicate_keeps_the_apply_recommendation() -> None:
    changes = view_of.applied_detection_changes_of(_pair())
    duplicate = view_of.overlap_duplicates(changes)[0]

    assert duplicate["uncovered"] == []
    assert removal.removal_ask(duplicate, changes, "Case")[0]["recommendation"] == removal.APPLY


@pytest.mark.asyncio
async def test_removal_states_read_the_decision_of_each_duplicate() -> None:
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES

    events = [*_pair(), _applied(["T1070.004"], ["1001"], _NOW + timedelta(hours=1))]
    terminal = sorted(WORK_ITEM_TERMINAL_STATUSES)[0]
    rows = [
        ("ctem:production-change:rule:912", "open", {"changes": [{"remove_event_id": str(events[1].id)}]}),
        ("ctem:production-change:rule:1001", terminal, {"changes": [{"remove_event_id": str(events[2].id)}]}),
    ]

    class _Result:
        def all(self) -> list[Any]:
            return rows

    class _Db:
        async def execute(self, _query: Any) -> _Result:
            return _Result()

    states = await removal.removal_states(_Db(), events)

    assert states == {str(events[1].id): view_of.REMOVAL_OPEN, str(events[2].id): view_of.REMOVAL_DECIDED}
    assert await removal.removal_states(None, _pair()[:1]) == {}


def test_the_removal_decision_is_keyed_on_the_newer_rule_with_its_rollback() -> None:
    changes = view_of.applied_detection_changes_of(_pair())
    duplicate = view_of.overlap_duplicates(changes)[0]
    case_id = uuid.uuid4()

    entry = removal.removal_entry(duplicate, case_id, "Ransomware on the VPN")
    ask, title, description = removal.removal_ask(duplicate, changes, "Ransomware on the VPN")
    payload = removal.removal_payload(duplicate, entry)

    assert removal.removal_key(duplicate) == "ctem:production-change:rule:912"
    assert entry["kind"] == removal.OVERLAP_REMOVAL and entry["rollback"] == "delete rule 912"
    assert entry["duplicates_ids"] == ["784"] and entry["case_id"] == str(case_id)
    assert payload["gate"] == "ctem.production_change" and payload["changes"] == [entry]
    assert [o["key"] for o in ask["options"]] == [removal.APPLY, removal.KEEP_BOTH, removal.DECLINED]
    assert ask["recommendation"] == removal.APPLY
    assert "rule 912" in ask["question"] and "rule 784" in ask["question"]
    assert "delete rule 912" in description and "rule 912" in title


def test_a_duplicate_with_the_same_ids_is_keyed_on_its_event() -> None:
    events = [
        _applied(["T1221"], ["784"], _NOW - timedelta(hours=1)),
        _applied(["T1221"], ["784"], _NOW),
    ]
    changes = view_of.applied_detection_changes_of(events)
    duplicate = view_of.overlap_duplicates(changes)[0]

    assert removal.removal_rule(duplicate) == str(events[1].id)
    assert "change 2 via defender duplicates change 1 via defender" in view_of.overlap_sentence(events)


@pytest.mark.asyncio
async def test_one_removal_decision_per_duplicate_then_joined(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item as work_item_mod

    stored: dict[str, dict[str, Any]] = {}
    notes: list[str] = []

    async def _create(**kwargs: Any) -> dict[str, Any]:
        key = kwargs["correlation_key"]
        if key in stored:
            return {**stored[key], "deduplicated": True}
        stored[key] = {"id": str(uuid.uuid4()), "payload": kwargs["payload"], "ask": kwargs["ask"]}
        return stored[key]

    async def _update(item_id: str, **kwargs: Any) -> dict[str, Any]:
        notes.append(kwargs.get("note") or "")
        for item in stored.values():
            if item["id"] == item_id:
                item["payload"] = kwargs["payload"]
        return {}

    async def _never(_key: str, _event: object) -> bool:
        return False

    monkeypatch.setattr(work_item_mod, "create_work_item", _create)
    monkeypatch.setattr(work_item_mod, "update_work_item", _update)
    monkeypatch.setattr(removal, "_decided_before", _never)
    events = _pair()
    first_case = SimpleNamespace(id=uuid.uuid4(), title="Case one")

    filed = await removal.file_overlap_removals(first_case, events, user_id=uuid.uuid4(), agent_id=uuid.uuid4())
    again = await removal.file_overlap_removals(first_case, events, user_id=uuid.uuid4(), agent_id=uuid.uuid4())
    other_case = SimpleNamespace(id=uuid.uuid4(), title="Case two")
    joined = await removal.file_overlap_removals(other_case, events, user_id=uuid.uuid4(), agent_id=uuid.uuid4())

    assert list(stored) == ["ctem:production-change:rule:912"]
    assert filed[0]["joined"] is False and again[0]["joined"] is False
    assert filed[0]["decision_item_id"] == again[0]["decision_item_id"] == joined[0]["decision_item_id"]
    assert joined[0]["joined"] is True and len(notes) == 1
    cases = [c["case_id"] for c in stored["ctem:production-change:rule:912"]["payload"]["changes"]]
    assert cases == [str(first_case.id), str(other_case.id)]


@pytest.mark.asyncio
async def test_a_removal_already_decided_is_not_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item as work_item_mod

    created: list[Any] = []

    async def _create(**kwargs: Any) -> dict[str, Any]:
        created.append(kwargs)
        return {"id": "x"}

    async def _decided(_key: str, _event: object) -> bool:
        return True

    monkeypatch.setattr(work_item_mod, "create_work_item", _create)
    monkeypatch.setattr(removal, "_decided_before", _decided)
    case = SimpleNamespace(id=uuid.uuid4(), title="Case one")

    assert await removal.file_overlap_removals(case, _pair(), user_id=uuid.uuid4(), agent_id=None) == []
    assert created == []


def test_no_card_of_the_case_folds_into_the_removal_decision() -> None:
    entry = {"kind": removal.OVERLAP_REMOVAL, "case_id": str(uuid.uuid4())}

    assert not fold.decides_card({"changes": [entry]}, {"technique": "T1133"})
    assert not fold.decides_card({"changes": [entry]}, {})
