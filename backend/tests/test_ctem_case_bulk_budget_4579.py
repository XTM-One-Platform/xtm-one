"""A bulk update answers within its time budget (#4579).

``bulk_update_ctem_cases`` commits each case on its own: a call cut by the agent tool limit
used to lose its whole answer while the cases it reached were already closed. The tool now
stops before the next case once its budget is spent and answers the ids not reached in
``pending``; a case already in the requested state comes back in ``unchanged`` (its update is
refused before any write, so no second close), never in ``failed``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.builtin_tools import ctem_cases as tools_module
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import close_cancel
from tests.test_ctem_case_tools import _case, env  # noqa: F401 - fixture

EVIDENCE = "Not relevant: the asset left the scope"
CLOSE = {"state": "resolved", "resolution_kind": "not_relevant", "reason": "Out of scope", "evidence": EVIDENCE}


@pytest.fixture
def timed(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    """Twenty cases; each written case costs one second of a fake clock; closes are counted."""
    ids = [str(env.case.id)]
    for n in range(19):
        other = _case(title=f"Upgrade package {n}", keys=[f"upgrade:pkg{n}@1.0"])
        env.created[other.id] = other
        ids.append(str(other.id))
    env.ids = ids
    env.now = 0.0
    env.writes = []
    env.closes = []
    real_update, real_cancel = store.update_case, close_cancel.cancel_on_close

    async def _update_case(db: Any, case: Any, **kw: Any) -> Any:
        answer = await real_update(db, case, **kw)
        env.writes.append(str(case.id))
        env.now += 1.0
        return answer

    async def _cancel(db: Any, case: Any, **kw: Any) -> Any:
        env.closes.append(str(case.id))
        return await real_cancel(db, case, **kw)

    monkeypatch.setattr(store, "update_case", _update_case)
    monkeypatch.setattr(close_cancel, "cancel_on_close", _cancel)
    monkeypatch.setattr(tools_module, "_bulk_clock", lambda: env.now)
    monkeypatch.setattr(tools_module, "_BULK_TIME_BUDGET_SECONDS", 5.0)
    return env


def _all_cases(env: SimpleNamespace) -> dict[str, Any]:  # noqa: F811
    return {str(c.id): c for c in [env.case, *env.created.values()]}


async def test_a_call_past_its_budget_answers_the_cases_not_reached_as_pending(timed: SimpleNamespace) -> None:
    body = json.loads(await timed.call("bulk_update_ctem_cases", case_ids=timed.ids, **CLOSE))
    assert body["updated"] == timed.ids[:5]
    assert body["pending"] == timed.ids[5:]
    assert body["failed"] == [] and body["unchanged"] == []
    # Only the five reached were written and closed.
    assert timed.writes == timed.ids[:5] and timed.closes == timed.ids[:5]
    states = {cid: c.state for cid, c in _all_cases(timed).items()}
    assert [states[cid] for cid in timed.ids[:5]] == ["resolved"] * 5
    assert {states[cid] for cid in timed.ids[5:]} == {"new"}


async def test_the_retry_answers_the_closed_cases_unchanged_and_closes_them_once(
    timed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await timed.call("bulk_update_ctem_cases", case_ids=timed.ids, **CLOSE)
    # The retry gets room for the fifteen cases left.
    monkeypatch.setattr(tools_module, "_BULK_TIME_BUDGET_SECONDS", 100.0)
    body = json.loads(await timed.call("bulk_update_ctem_cases", case_ids=timed.ids, **CLOSE))
    assert body["unchanged"] == timed.ids[:5]
    assert body["updated"] == timed.ids[5:]
    assert body["failed"] == [] and body["pending"] == []
    # No second close on the five the first call reached.
    assert sorted(timed.closes) == sorted(timed.ids)
    assert {c.state for c in _all_cases(timed).values()} == {"resolved"}


async def test_a_call_within_its_budget_answers_as_before_with_empty_new_lists(timed: SimpleNamespace) -> None:
    body = json.loads(await timed.call("bulk_update_ctem_cases", case_ids=timed.ids[:3], **CLOSE))
    # #7456: a close also says how wide it was, per case.
    signals = body.pop("signals")
    assert set(signals) == set(timed.ids[:3]) and all(set(said) == {"closed_with"} for said in signals.values())
    assert body == {"updated": timed.ids[:3], "failed": [], "unchanged": [], "pending": []}


async def test_a_refusal_other_than_already_in_state_still_fails(timed: SimpleNamespace) -> None:
    body = json.loads(
        await timed.call(
            "bulk_update_ctem_cases",
            case_ids=timed.ids[:2],
            state="resolved",
            resolution_kind="gone",
            evidence=EVIDENCE,
        )
    )
    assert body["updated"] == [] and body["unchanged"] == [] and body["pending"] == []
    assert [f["id"] for f in body["failed"]] == timed.ids[:2]


def test_the_tool_description_states_the_budget(timed: SimpleNamespace) -> None:
    bulk = next(d for d in timed.defs if d.name == "bulk_update_ctem_cases")
    assert "pending" in bulk.description and "unchanged" in bulk.description and "150 s budget" in bulk.description
