"""The #6302 repair reopens a case the unaffected-close pass resolved while a member is exposed, and only then."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.repairs import unaffected_close_repair as repair
from app.services.ctem.risks import close_reasons

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def all(self) -> Any:
        return self._value

    def scalars(self) -> Any:
        return SimpleNamespace(all=lambda: self._value)


def _db(case: Any, last: Any, issues: list[str], signals: list[Any], members: list[Any]) -> Any:
    answers = [_Result(last), _Result([(i,) for i in issues]), _Result(signals), _Result([]), _Result(members)]
    added: list[Any] = []

    async def execute(_query: Any) -> _Result:
        return answers.pop(0)

    async def flush() -> None:
        return None

    class _Nested:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_a: Any) -> bool:
            return False

    return SimpleNamespace(execute=execute, add=added.append, flush=flush, begin_nested=_Nested, added=added)


def _setup(monkeypatch: pytest.MonkeyPatch, verdicts: list[close_reasons.Verdict]) -> tuple[Any, Any]:
    from app.services.ctem.scoping import open_cases

    case_id = uuid.uuid4()
    case = SimpleNamespace(
        id=case_id,
        organization_id=uuid.uuid4(),
        state="resolved",
        resolution_kind=close.RESOLUTION,
        tickets=[],
        vertical="vulnerability",
    )
    signal = SimpleNamespace(id=uuid.uuid4())
    member = SimpleNamespace(external_id=str(signal.id), open=False)
    last = SimpleNamespace(
        id=uuid.uuid4(), to_value="resolved", actor="system", reason=f"{close.EVIDENCE}: 1 not affected, 0 stale"
    )

    async def candidates(_db: Any, _after: Any) -> Any:
        yield case_id

    async def locked(_db: Any, _id: Any) -> Any:
        return case

    async def decide(*_a: Any, **_kw: Any) -> list[close_reasons.Verdict]:
        return verdicts

    async def stale(*_a: Any, **_kw: Any) -> int:
        return 30

    monkeypatch.setattr(repair, "_candidates", candidates)
    monkeypatch.setattr(open_cases, "locked_case", locked)
    monkeypatch.setattr(close, "decide_case", decide)
    monkeypatch.setattr(close, "_stale_days", stale)
    monkeypatch.setattr("app.services.ctem.core.system_actor.SYSTEM_ACTOR", "system", raising=False)
    db = _db(case, last, [f"signal:{signal.id}"], [signal], [member])
    return db, (case, member)


async def test_a_case_with_an_exposed_member_reopens(monkeypatch: pytest.MonkeyPatch) -> None:
    db, (case, member) = _setup(
        monkeypatch,
        [close_reasons.Verdict("lapt-fili-0028", close.EXPOSED, "lapt-fili-0028: exposed, finding open at Defender")],
    )
    reopened, read, _last = await repair.reopen_wrong_unaffected_closes(db, now=NOW)
    assert (reopened, read) == (1, 1)
    assert case.state != "resolved" and case.resolution_kind is None
    assert member.open is True


async def test_a_case_still_not_affected_stays_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    db, (case, member) = _setup(
        monkeypatch, [close_reasons.Verdict("lapt-fili-7618", close_reasons.NOT_AFFECTED, "lapt-fili-7618: not affected, on the fix")]
    )
    reopened, read, _last = await repair.reopen_wrong_unaffected_closes(db, now=NOW)
    assert (reopened, read) == (0, 1)
    assert case.state == "resolved" and member.open is False
