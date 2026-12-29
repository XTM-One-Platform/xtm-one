# SPDX-License-Identifier: Apache-2.0

"""A close decision its gate write would refuse is refused when the item is parked, before any card (#5092)."""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item as wi
from app.services.ctem.decisions import gate_order as order
from app.services.ctem.scoping import case_history

_CASE = uuid.UUID("5e0c9a12-3b4d-4e5f-8a6b-7c8d9e0f1a2b")
_CLOSE = f"ctem:close-without-retest:{_CASE}"
_SCOPING = f"ctem:scoping-not-relevant:{_CASE}"


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalars(self) -> _Result:
        return self

    def first(self) -> Any:
        return self._value


class _Db:
    def __init__(self, state: str | None) -> None:
        self.state = state
        self.queries = 0

    async def execute(self, _query: Any) -> _Result:
        self.queries += 1
        return _Result(self.state)


def _ev(kind: str, to: str = "", what: str = "") -> Any:
    return SimpleNamespace(kind=kind, to_value=to, reason=what, at=None)


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    events: list[Any] = []

    async def _events_of(_db: Any, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[Any]]:
        return {cid: list(events) for cid in case_ids}

    monkeypatch.setattr(case_history, "events_of", _events_of)
    return events


@pytest.mark.parametrize("state", ["new", "analyzing"])
async def test_a_close_without_retest_in_scoping_is_refused_before_any_card(state: str, history: list[Any]) -> None:
    history += [_ev("note"), _ev("gate")]
    with pytest.raises(ValueError) as refused:
        await order.refuse_close_out_of_phase(_Db(state), _CLOSE, True)
    text = str(refused.value)
    assert "discovery or scoping" in text and "ctem.scoping.not_relevant" in text
    assert text.endswith(order.NOTHING_SENT) and "Nothing was changed" not in text


async def test_a_scoping_close_with_an_open_evidence_request_is_refused(history: list[Any]) -> None:
    history.append(_ev("evidence_request", "open", "Confirm polkit version on the 39 Linux servers"))
    with pytest.raises(ValueError) as refused:
        await order.refuse_close_out_of_phase(_Db("analyzing"), _SCOPING, True)
    assert "polkit" in str(refused.value) and str(refused.value).endswith(order.NOTHING_SENT)


@pytest.mark.parametrize(
    ("state", "kinds"),
    [("validating", []), ("remediating", []), ("analyzing", ["validation"]), ("new", ["ticket"])],
)
async def test_a_close_past_validation_is_written_as_today(state: str, kinds: list[str], history: list[Any]) -> None:
    history += [_ev(kind) for kind in kinds]
    await order.refuse_close_out_of_phase(_Db(state), _CLOSE, True)


async def test_nothing_is_read_for_another_gate_an_answer_or_a_missing_case(history: list[Any]) -> None:
    db = _Db("analyzing")
    await order.refuse_close_out_of_phase(db, f"ctem:review:{_CASE}", True)
    await order.refuse_close_out_of_phase(db, _CLOSE, False)
    await order.refuse_close_out_of_phase(db, "ctem:close-without-retest:not-a-uuid", True)
    await order.refuse_close_out_of_phase(db, "dev:x", True)
    assert db.queries == 0
    await order.refuse_close_out_of_phase(_Db(None), _CLOSE, True)


def test_both_decision_writes_run_the_phase_check_before_the_card() -> None:
    """Create and the update that parks for a person both run it, each before the mobilize warning."""
    for fn in (wi.create_work_item, wi.update_work_item):
        source = inspect.getsource(fn)
        assert "refuse_close_out_of_phase" in source
        assert source.index("refuse_close_out_of_phase") < source.index("mobilize_before_review_warning")
