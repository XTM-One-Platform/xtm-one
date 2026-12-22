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


def _applied(
    techniques: list[str],
    ids: list[str],
    at: datetime,
    rollback: str = "delete it",
    replaces: list[str] | None = None,
    integration: str = "defender",
    kind: str = "detection_rule",
    pushed: str = "rule pushed",
    rules: list[dict[str, Any]] | None = None,
) -> Any:
    detail: dict[str, Any] = {"ids": ids, "rollback": rollback, "techniques": techniques}
    if replaces:
        detail["replaces"] = replaces
    if rules:
        detail["rules"] = rules
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind="applied_change",
        to_value=kind,
        from_value=integration,
        reason=pushed,
        evidence=json.dumps(detail),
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
    assert "duplicates" not in line and "their queries were not compared" in line
    assert "removal of rule 912 is tracked as its own production change" in line
    assert line.count("on T1070.004") == 1
    assert "The newer one" not in line and "No production change is filed" not in line


def test_the_sentence_claims_a_tracked_removal_only_when_its_decision_exists() -> None:
    events = _pair()

    unfiled = view_of.overlap_sentence(events)
    decided = view_of.overlap_sentence(events, {str(events[1].id): view_of.REMOVAL_DECIDED})

    assert "tracked" not in unfiled
    assert "No production change is filed yet on the removal of rule 912: keep every rule until one is." in unfiled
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


def test_rules_that_only_share_a_technique_are_kept_until_compared() -> None:
    # #6381 (l): a shared technique id is not the same coverage.
    events = [
        _applied(["T1221"], ["784"], _NOW - timedelta(hours=2), pushed="Two registry keys read by one process"),
        _applied(["T1221"], ["912"], _NOW, pushed="Two registry keys read on one device in 5 minutes"),
    ]
    changes = view_of.applied_detection_changes_of(events)
    duplicate = view_of.overlap_duplicates(changes)[0]

    ask, _title, description = removal.removal_ask(duplicate, changes, "Case")

    assert duplicate["uncovered"] == [] and ask["recommendation"] == removal.KEEP_BOTH
    assert "queries were not compared" in ask["context"] and "keeps the coverage" not in json.dumps(ask) + description
    assert "read by one process" in description and "on one device in 5 minutes" in description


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
    assert ask["recommendation"] == removal.KEEP_BOTH
    assert "rule 912" in ask["question"] and "rule 784" in ask["question"]
    assert "delete rule 912" in description and "rule 912" in title


def test_the_same_rule_recorded_twice_is_one_deployment_never_a_duplicate() -> None:
    # #6381: two records of rule 784 are the same deployment; removing either would remove the rule.
    events = [
        _applied(["T1221"], ["784"], _NOW - timedelta(hours=1)),
        _applied(["T1221"], ["784"], _NOW),
    ]
    changes = view_of.applied_detection_changes_of(events)

    assert view_of.overlap_duplicates(changes) == []
    assert view_of.overlap_sentence(events) == ""


_A, _B, _C = ("T1555.003", ["744"]), ("T1003.001", ["745"]), ("T1059.001", ["746"])


def _combined_then_per_rule() -> list[Any]:
    """#6381: one deployment of rules 744, 745, 746 recorded combined, then once per rule."""
    return [
        _applied([_A[0], _B[0], _C[0]], [*_A[1], *_B[1], *_C[1]], _NOW - timedelta(hours=3)),
        _applied([_A[0]], _A[1], _NOW - timedelta(hours=2)),
        _applied([_B[0]], _B[1], _NOW - timedelta(hours=2)),
        _applied([_C[0]], _C[1], _NOW - timedelta(hours=2)),
    ]


def test_a_combined_record_and_its_per_rule_records_give_no_duplicate() -> None:
    events = _combined_then_per_rule()
    changes = view_of.applied_detection_changes_of(events)

    assert view_of.overlap_duplicates(changes) == []
    assert view_of.overlap_groups(changes) == []
    assert view_of.overlap_sentence(events) == ""
    assert [c["ids"] for c in view_of.deployed_rules(changes)] == [["744"], ["745"], ["746"]]


def test_a_combined_record_alone_stays_one_deployment() -> None:
    events = [*_combined_then_per_rule()[:2]]
    changes = view_of.applied_detection_changes_of(events)

    assert [c["ids"] for c in view_of.deployed_rules(changes)] == [["744", "745", "746"]]
    assert view_of.overlap_duplicates(changes) == []


@pytest.mark.asyncio
async def test_a_replacement_rule_is_never_asked_for_removal_nor_the_rule_it_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import work_item as work_item_mod

    created: list[Any] = []

    async def _create(**kwargs: Any) -> dict[str, Any]:
        created.append(kwargs)
        return {"id": "x"}

    async def _never(_key: str, _event: object) -> bool:
        return False

    monkeypatch.setattr(work_item_mod, "create_work_item", _create)
    monkeypatch.setattr(removal, "_decided_before", _never)
    events = [*_combined_then_per_rule(), _applied([_A[0]], ["875"], _NOW, replaces=_A[1])]
    changes = view_of.applied_detection_changes_of(events)

    assert view_of.overlap_duplicates(changes) == []
    case = SimpleNamespace(id=uuid.uuid4(), title="Case")
    assert await removal.file_overlap_removals(case, events, user_id=uuid.uuid4(), agent_id=None) == []
    assert created == []
    # The replaced rule no longer covers its technique; the replacement does.
    assert [c["ids"] for c in view_of.covering_changes(changes, _A[0])] == [["875"]]


def test_an_older_change_with_a_replaced_rule_is_not_counted_as_cover() -> None:
    # Combined 744+745 on T1555.003 and T1003.001, 744 replaced by 875 (T1555.003), then 900 on T1555.003.
    events = [
        _applied([_A[0], _B[0]], [*_A[1], *_B[1]], _NOW - timedelta(hours=3)),
        _applied([_A[0]], ["875"], _NOW - timedelta(hours=2), replaces=_A[1]),
        _applied([_A[0], _B[0]], ["900"], _NOW),
    ]
    changes = view_of.applied_detection_changes_of(events)
    duplicates = view_of.overlap_duplicates(changes)

    # The combined record lost rule 744: neither cover nor a duplicate; 900 repeats 875 on T1555.003 only.
    assert [(d["first"]["ids"], d["newer"]["ids"]) for d in duplicates] == [(["875"], ["900"])]
    later = duplicates[0]
    assert later["uncovered"] == [_B[0]]
    ask, _title, _description = removal.removal_ask(later, changes, "Case")
    assert ask["recommendation"] == removal.KEEP_BOTH and "drops the detection" in ask["context"]


def test_record_applied_change_writes_the_replaced_ids() -> None:
    import contextlib

    from app.services import ctem_case_loop as loop

    added: list[Any] = []
    db: Any = SimpleNamespace(add=added.append)
    case: Any = SimpleNamespace(id=uuid.uuid4(), state="remediating", status=None)
    change = {
        "integration": "defender",
        "kind": "detection_rule",
        "pushed": "Credentials from the Windows credential manager (T1555.003)",
        "ids": ["875"],
        "replaces": ["744", " ", "875"],
        "rollback": "delete rule 875",
    }
    with contextlib.suppress(Exception):
        loop.record_applied_change(db, case, change, actor="agent", now=_NOW)
    event = next(e for e in added if getattr(e, "kind", "") == "applied_change")

    assert json.loads(event.evidence)["replaces"] == ["744"]
    assert json.loads(event.evidence)["platform"] == "defender"


def test_two_distinct_live_rules_on_one_technique_still_give_one_removal_decision() -> None:
    events = [*_combined_then_per_rule(), _applied([_A[0]], ["912"], _NOW)]
    changes = view_of.applied_detection_changes_of(events)
    duplicates = view_of.overlap_duplicates(changes)

    assert [(d["first"]["ids"], d["newer"]["ids"]) for d in duplicates] == [(["744"], ["912"])]
    assert duplicates[0]["uncovered"] == []
    assert removal.removal_key(duplicates[0]) == "ctem:production-change:rule:912"


_SPELLINGS = (
    "defender (Microsoft Defender XDR custom detection rules)",
    "Microsoft Defender XDR custom detection rules",
)


def _combined_twice(second: str = _SPELLINGS[1], kind: str = "detection_rule") -> list[Any]:
    """#6381: one deployment of rules 744, 745, 746 recorded twice."""
    ids = ["744", "745", "746"]
    return [
        _applied(["T1221"], ids, _NOW - timedelta(hours=3), integration=_SPELLINGS[0]),
        _applied(["T1221"], ids, _NOW - timedelta(hours=2), integration=second, kind=kind),
    ]


@pytest.mark.parametrize(
    ("second", "kind"),
    [
        (_SPELLINGS[1], "detection_rule"),  # (a)
        (_SPELLINGS[0], "configuration"),  # (b)
        ("the tenant's console", "detection_rule"),  # names no provider: unknown, never a removal
    ],
)
def test_one_deployment_recorded_twice_asks_for_nothing(second: str, kind: str) -> None:
    events = _combined_twice(second, kind)
    changes = view_of.applied_detection_changes_of(events)

    assert view_of.overlap_duplicates(changes) == []
    assert view_of.overlap_sentence(events) == ""


def test_the_same_ids_on_two_known_platforms_are_two_deployments() -> None:
    events = [
        _applied(["T1221"], ["784"], _NOW - timedelta(hours=1)),
        _applied(["T1221"], ["784"], _NOW, integration="Microsoft Sentinel analytics rules"),
    ]
    changes = view_of.applied_detection_changes_of(events)
    duplicate = view_of.overlap_duplicates(changes)[0]

    ask = removal.removal_ask(duplicate, changes, "Case")[0]

    assert ask["recommendation"] == removal.KEEP_BOTH
    assert "rule 784 via Microsoft Sentinel recorded on 17 December 2026" in ask["question"]
    assert "rule 784 via Microsoft Defender XDR" in ask["question"]


def test_the_removal_leaves_out_the_rules_another_change_holds() -> None:
    # (c): [744, 745, 746] then [744, 912]: rule 744 stays, whatever the recorded rollback says.
    events = [
        _applied(["T1221"], ["744", "745", "746"], _NOW - timedelta(hours=2)),
        _applied(["T1221"], ["744", "912"], _NOW, "disable 744 and delete 912"),
    ]
    changes = view_of.applied_detection_changes_of(events)
    duplicate = view_of.overlap_duplicates(changes)[0]

    ask, _title, description = removal.removal_ask(duplicate, changes, "Case")
    entry = removal.removal_entry(duplicate, uuid.uuid4())

    assert entry["remove_ids"] == ["912"] and entry["keep_ids"] == ["744"]
    assert removal.removal_key(duplicate) == "ctem:production-change:rule:912"
    assert ask["recommendation"] == removal.KEEP_BOTH
    assert "also reverts rule 744, which must stay deployed" in ask["context_full"]
    assert "Never run that rollback as written: ids 744" in description


def test_replaces_retires_a_rule_under_another_spelling() -> None:
    # (d)
    events = [
        _applied(["T1221"], ["744"], _NOW - timedelta(hours=2), integration=_SPELLINGS[0]),
        _applied(["T1221"], ["875"], _NOW, replaces=["744"], integration=_SPELLINGS[1]),
    ]
    changes = view_of.applied_detection_changes_of(events)

    assert view_of.overlap_duplicates(changes) == []
    assert [c["ids"] for c in view_of.covering_changes(changes, "T1221")] == [["875"]]


@pytest.mark.parametrize("second", _SPELLINGS)
def test_a_deployment_recorded_twice_then_a_new_rule_asks_about_the_new_rule_only(second: str) -> None:
    # (e), (f), (g)
    events = [*_combined_twice(second), _applied(["T1221"], ["912"], _NOW, integration="defender")]
    changes = view_of.applied_detection_changes_of(events)
    duplicates = view_of.overlap_duplicates(changes)

    assert [d["remove_ids"] for d in duplicates] == [["912"]]
    ask, title, _description = removal.removal_ask(duplicates[0], changes, "Case")
    assert ask["recommendation"] == removal.KEEP_BOTH
    for text in (ask["question"], ask["context"], ask["options"][0]["effect"], title):
        assert "rule 912" in text and "rules 744, 745, 746" in text and "change 1" not in text


def test_a_change_of_several_rules_with_no_technique_each_is_never_recommended_for_removal() -> None:
    # (j): 912 on T1221, then one flat record of three rules whose text names T1221 only.
    events = [
        _applied(["T1221"], ["912"], _NOW - timedelta(hours=1)),
        _applied(["T1221"], ["744", "745", "746"], _NOW),
    ]
    changes = view_of.applied_detection_changes_of(events)
    duplicate = view_of.overlap_duplicates(changes)[0]

    ask = removal.removal_ask(duplicate, changes, "Case")[0]

    assert duplicate["uncovered"] == [] and ask["recommendation"] == removal.KEEP_BOTH
    assert "can also revert rules that detect something else" in ask["context_full"]


def test_the_card_opens_on_what_the_removal_loses_when_its_context_is_cut() -> None:
    changes = view_of.applied_detection_changes_of(_pair())
    duplicate = view_of.overlap_duplicates(changes)[0]

    ask = removal.removal_ask(duplicate, changes, "A case title " * 12)[0]

    assert "their queries were not compared" in ask["context"]


def test_an_id_a_person_cannot_read_is_named_by_its_end() -> None:
    rule = "0f8fad5b-d9cb-469f-a165-70867728950e"
    events = [_applied(["T1221"], [rule], _NOW)]

    assert view_of.change_label(view_of.applied_detection_changes_of(events)[0]) == "rule ending in 28950e"


@pytest.mark.parametrize(
    ("text", "key"),
    [
        *((s, "defender") for s in _SPELLINGS),
        ("Microsoft Defender custom detection", "defender"),
        ("mde", "defender"),
        ("Microsoft Sentinel analytics rules", "sentinel"),
        ("Azure Sentinel", "sentinel"),
        ("splunk", "splunk"),
        ("CrowdStrike Next-Gen SIEM", "crowdstrike_ngsiem"),
        ("SentinelOne", "sentinelone"),
        ("Microsoft Sentinel, Google SecOps", ""),
        ("Microsoft", ""),
        ("", ""),
    ],
)
def test_one_platform_has_one_key_whatever_its_spelling(text: str, key: str) -> None:
    from app.services.ctem_detection_platform import detection_platform

    assert detection_platform(text) == key


def _rule(rule_id: str, technique: str, change: str = "created", **more: Any) -> dict[str, Any]:
    return {"id": rule_id, "techniques": [technique], "change": change, "rollback": f"undo {rule_id}", **more}


def _three_rules(at: datetime, change: str = "created") -> Any:
    rules = [_rule("744", "T1221", change, title="Registry keys read"), _rule("745", "T1003"), _rule("746", "T1059")]
    return _applied(["T1221", "T1003", "T1059"], ["744", "745", "746"], at, "undo all", rules=rules)


def test_an_overlap_with_one_rule_of_a_change_names_that_rule_only() -> None:
    # (h)
    events = [_three_rules(_NOW - timedelta(hours=1)), _applied(["T1221"], ["912"], _NOW)]
    changes = view_of.applied_detection_changes_of(events)
    (duplicate,) = view_of.overlap_duplicates(changes)

    ask, title, description = removal.removal_ask(duplicate, changes, "Case")

    assert duplicate["remove_ids"] == ["912"] and duplicate["first"]["ids"] == ["744"]
    assert 'rule 744 "Registry keys read"' in ask["question"]
    for text in (json.dumps(ask), title, description):
        assert "745" not in text and "746" not in text
    assert "recorded as one change" not in description


def test_the_removal_of_one_rule_of_a_change_holds_that_rule_and_its_rollback() -> None:
    # (i)
    events = [_applied(["T1221"], ["912"], _NOW - timedelta(hours=1)), _three_rules(_NOW)]
    changes = view_of.applied_detection_changes_of(events)
    (duplicate,) = view_of.overlap_duplicates(changes)

    entry = removal.removal_entry(duplicate, uuid.uuid4())

    assert entry["remove_ids"] == ["744"] and entry["rollback"] == "undo 744" and entry["keep_ids"] == []
    assert duplicate["uncovered"] == [] and removal.removal_key(duplicate) == "ctem:production-change:rule:744"
    # The other two rules of the change keep covering their own technique.
    assert [c["ids"] for c in view_of.covering_changes(changes, "T1003")] == [["745"]]


def test_a_modified_rule_is_restored_never_deleted() -> None:
    events = [_applied(["T1221"], ["912"], _NOW - timedelta(hours=1)), _three_rules(_NOW, "modified")]
    changes = view_of.applied_detection_changes_of(events)
    (duplicate,) = view_of.overlap_duplicates(changes)

    ask, title, description = removal.removal_ask(duplicate, changes, "Case")

    assert removal.removal_entry(duplicate, uuid.uuid4())["remove_change"] == "modified"
    assert ask["question"].startswith("Restore rule 744") and "restore rule 744" in title
    assert "never delete it" in description and "is removed" not in ask["options"][0]["effect"]


def test_replacing_one_rule_of_a_change_leaves_its_other_rules_as_cover() -> None:
    events = [_three_rules(_NOW - timedelta(hours=1)), _applied(["T1221"], ["875"], _NOW, replaces=["744"])]
    changes = view_of.applied_detection_changes_of(events)

    assert view_of.overlap_duplicates(changes) == []
    assert [c["ids"] for c in view_of.covering_changes(changes, "T1221")] == [["875"]]
    assert [c["ids"] for c in view_of.covering_changes(changes, "T1003")] == [["745"]]


def test_the_removal_of_a_rule_knows_the_technique_a_later_record_added() -> None:
    events = [
        _applied(["T1221"], ["784"], _NOW - timedelta(hours=3)),
        _applied(["T1221"], ["912"], _NOW - timedelta(hours=2)),
        _applied(["T1221", "T1486"], ["912"], _NOW, kind="configuration"),
    ]
    (duplicate,) = view_of.overlap_duplicates(view_of.applied_detection_changes_of(events))

    assert duplicate["remove_ids"] == ["912"] and duplicate["uncovered"] == ["T1486"]


@pytest.mark.asyncio
async def test_removal_states_tell_two_rules_of_one_event_apart() -> None:
    events = [
        _applied(["T1221", "T1003"], ["912"], _NOW - timedelta(hours=1)),
        _three_rules(_NOW),
    ]
    event_id = str(events[1].id)
    rows = [("ctem:production-change:rule:744", "open", {"changes": [{"remove_event_id": event_id}]})]

    class _Db:
        async def execute(self, _query: Any) -> Any:
            return SimpleNamespace(all=lambda: rows)

    states = await removal.removal_states(_Db(), events)

    assert states == {f"{event_id}#744": view_of.REMOVAL_OPEN}
    line = view_of.overlap_sentence(events, states)
    assert 'removal of rule 744 "Registry keys read" is tracked' in line
    assert "No production change is filed yet on the removal of rule 745" in line


_CHANGE = {
    "integration": "defender",
    "kind": "detection_rule",
    "pushed": "Two rules",
    "ids": ["744", "745"],
    "rollback": "undo both",
}


@pytest.mark.parametrize(
    "rules",
    [
        "744",
        [_rule("744", "T1221")],  # 745 is left out
        [_rule("744", "T1221"), _rule("745", "T1003"), _rule("999", "T1003")],
        [_rule("744", "T1221", "deleted"), _rule("745", "T1003")],
        [{**_rule("744", "T1221"), "rollback": ""}, _rule("745", "T1003")],
    ],
)
def test_rules_that_do_not_describe_each_id_are_refused(rules: Any) -> None:
    from app.services import ctem_case_loop as loop
    from app.services.ctem_cases import CaseRuleError

    db: Any = SimpleNamespace(add=lambda _row: None)
    case: Any = SimpleNamespace(id=uuid.uuid4(), state="remediating", status=None)
    with pytest.raises(CaseRuleError, match="rules"):
        loop.record_applied_change(db, case, {**_CHANGE, "rules": rules}, now=_NOW)


def test_the_tool_schema_declares_every_field_the_record_reads() -> None:
    # (k)
    import inspect
    import re

    from app.services import ctem_case_loop as loop
    from app.services.builtin_tools import ctem_cases as tools

    def fields(function: Any, name: str) -> set[str]:
        return set(re.findall(rf'\b{name}\.get\("(\w+)"', inspect.getsource(function)))

    source = inspect.getsource(tools)
    block = source[source.index('"applied_change": {\n') :]
    block = block[: block.index('"risk": {\n')]
    declared = set(re.findall(r'"(\w+)": \{', block))

    read = fields(loop.record_applied_change, "change")
    assert {"integration", "ids", "technique", "asset", "replaces", "rules"} <= read
    assert read <= declared and {"id", "techniques", "change", "rollback", "title"} <= declared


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
