# SPDX-License-Identifier: Apache-2.0

"""#6381: recording a detection change answers the other live changes on its technique as facts, never a card."""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item_case_decision_fold as fold
from app.services.ctem.cases.detection_platform import detection_platform
from app.services.ctem.reporting import cases_view as view_of
from tests.test_ctem_case_tools import env  # noqa: F401 - fixture
from tests.test_ctem_case_tools_budget import history  # noqa: F401 - fixture

_NOW = datetime(2026, 12, 22, 8, 0, tzinfo=UTC)
_SPELLINGS = (
    "defender (Microsoft Defender XDR custom detection rules)",
    "Microsoft Defender XDR custom detection rules",
)


def _applied(techniques: list[str], ids: list[str], hours: int, integration: str = "defender", **detail: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind="applied_change",
        to_value="detection_rule",
        from_value=integration,
        reason=f"rule {ids[0]} pushed",
        evidence=json.dumps({"ids": ids, "rollback": f"delete {ids[0]}", "techniques": techniques, **detail}),
        at=_NOW + timedelta(hours=hours),
    )


def _others(events: list[Any]) -> list[dict[str, Any]]:
    return view_of.same_technique_changes(view_of.applied_detection_changes_of(events), str(events[-1].id))


def test_the_facts_name_the_other_change_and_the_ids_both_hold() -> None:
    events = [_applied(["T1221"], ["744", "745"], 0), _applied(["T1486"], ["800"], 1), _applied(["T1221"], ["744"], 2)]

    assert _others(events) == [
        {
            "ids": ["744", "745"],
            "ids_in_other_changes": ["744"],
            "platform": "defender",
            "kind": "detection_rule",
            "techniques": ["T1221"],
            "asset": None,
            "pushed": "rule 744 pushed",
            "rollback": "delete 744",
            "at": _NOW.isoformat(),
        }
    ]


def test_the_same_id_on_another_platform_is_another_rule() -> None:
    events = [_applied(["T1221"], ["744"], 0, "Microsoft Sentinel analytics rules"), _applied(["T1221"], ["744"], 1)]

    assert [(o["platform"], o["ids_in_other_changes"]) for o in _others(events)] == [("sentinel", [])]


def test_a_parent_technique_counts_both_ways_and_another_asset_does_not() -> None:
    parent, child = _applied(["T1059"], ["1"], 0), _applied(["T1059.001"], ["2"], 1)
    assert len(_others([parent, child])) == len(_others([child, parent])) == 1

    on_a, on_b = _applied(["T1221"], ["1"], 0, asset="host-a"), _applied(["T1221"], ["2"], 1, asset="host-b")
    assert _others([on_a, on_b]) == []


def test_a_replaced_rule_is_not_live_whatever_the_spelling_of_its_platform() -> None:
    events = [
        _applied(["T1221"], ["744", "745"], 0, _SPELLINGS[0]),
        _applied(["T1221"], ["746"], 1, _SPELLINGS[0]),
        _applied(["T1221"], ["875"], 2, _SPELLINGS[1], replaces=["744", "746"]),
    ]

    assert [o["ids"] for o in _others(events)] == [["745"]]
    changes = view_of.applied_detection_changes_of(events)
    assert [c["ids"] for c in view_of.covering_changes(changes, "T1221")] == [["875"]]


async def test_a_second_change_on_a_technique_answers_facts_and_files_nothing(
    history: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import work_item

    filed: list[Any] = []

    async def _create(**kwargs: Any) -> dict[str, Any]:
        filed.append(kwargs)
        return {"id": str(uuid.uuid4())}

    async def _settled(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(work_item, "create_work_item", _create)
    monkeypatch.setattr(fold, "settle_gaps_after_applied_change", _settled)
    monkeypatch.setattr(fold, "settle_refiled_after_answer", _settled)
    answers = []
    for rule in ("784", "912"):
        change = {
            "integration": "defender",
            "kind": "detection_rule",
            "pushed": f"Template injection, rule {rule} (T1221)",
            "ids": [rule],
            "rollback": f"delete rule {rule}",
        }
        body = await history.call("update_ctem_case", case_id=str(history.case.id), applied_change=change)
        answers.append(json.loads(body)["updated"])

    assert "other_changes_same_technique" not in answers[0]
    [other] = answers[1]["other_changes_same_technique"]
    assert other["ids"] == ["784"] and other["rollback"] == "delete rule 784"
    assert filed == []


def test_record_applied_change_writes_the_replaced_ids_and_the_platform() -> None:
    from app.services.ctem.cases import change_record

    added: list[Any] = []
    db: Any = SimpleNamespace(add=added.append)
    case: Any = SimpleNamespace(id=uuid.uuid4(), state="remediating", status=None)
    change = {
        "integration": _SPELLINGS[1],
        "kind": "detection_rule",
        "pushed": "Credentials from the Windows credential manager (T1555.003)",
        "ids": ["875"],
        "replaces": ["744", " ", "875"],
        "rollback": "delete rule 875",
    }
    # The status move reads more of the case than this fake holds; the event is added before it.
    with contextlib.suppress(Exception):
        change_record.record_applied_change(db, case, change, actor="agent", now=_NOW)
    evidence = json.loads(next(e for e in added if getattr(e, "kind", "") == "applied_change").evidence)

    assert evidence["replaces"] == ["744"] and evidence["platform"] == "defender"


@pytest.mark.parametrize(
    ("text", "key"),
    [
        *((s, "defender") for s in _SPELLINGS),
        ("Microsoft Defender custom detection", "defender"),
        ("mde", "defender"),
        ("Azure Sentinel", "sentinel"),
        ("CrowdStrike Next-Gen SIEM", "crowdstrike_ngsiem"),
        ("SentinelOne", "sentinelone"),
        ("Microsoft Sentinel, Google SecOps", ""),
        ("Microsoft", ""),
        ("", ""),
    ],
)
def test_one_platform_has_one_key_whatever_its_spelling(text: str, key: str) -> None:
    assert detection_platform(text) == key


def test_no_card_folds_into_an_overlap_decision_filed_before() -> None:
    entry = {"kind": "overlap_removal", "case_id": str(uuid.uuid4())}

    assert not fold.decides_card({"changes": [entry]}, {"technique": "T1133"})
    assert not fold.decides_card({"changes": [entry]}, {})
