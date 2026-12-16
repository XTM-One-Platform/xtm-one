"""A spill rolls past ten full overflow parts, and a refusal names the overflow (#5710).

The spill of a retention tried at most ``OVERFLOW_RESOLVE_MAX_KEYS`` (10)
overflow parts. Once ``KEY``, ``KEY:part-2`` ... ``KEY:part-10`` were all at
the hard limit, every write that moved a field was refused with the LAST
part's message ("the value would be 66040 characters ... largest keys:
entries 66027"), read as if the source value were over the limit while the
source stood under half of it. The spill now tries up to
``OVERFLOW_MAX_PARTS``, and when every part is full the refusal says the
overflow is full and gives the source's own sizes.
"""

import uuid
from typing import Any

import pytest

import app.services.shared_state as shared_state_service
from app.core.config import settings
from app.services.shared_state import OVERFLOW_POINTER
from tests.test_shared_state_list_ops import COMPANY_AGENT, _Session, _state

BASE = "w-overflow"
# Open items never roll (archive_when): the value is bounded by moving their fields.
MAX_CHARS = 1000
POLICY: dict[str, Any] = {
    "max_chars": MAX_CHARS,
    "overflow_key": BASE,
    "keep_fields": ["key", "retest_status"],
    "item_key": "key",
    "archive_when": {"retest_status": "PASS"},
}


def _sessions(monkeypatch: pytest.MonkeyPatch, *sessions: Any) -> None:
    queue = list(sessions)
    monkeypatch.setattr("app.core.database.async_session", lambda: queue.pop(0))


def _limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "shared_state_value_soft_limit_chars", 0)
    monkeypatch.setattr(settings, "shared_state_value_hard_limit_chars", 2000)
    monkeypatch.setattr(settings, "shared_state_list_max_items", 0)


def _source() -> Any:
    # A small live list whose long fields already live in old parts.
    source = _state(
        {
            "entries": [
                {
                    "key": f"w-{i}",
                    "retest_status": "PENDING_BOOT",
                    "retest": f"{OVERFLOW_POINTER}{BASE}/entries/w-{i}#retest",
                }
                for i in range(5)
            ]
        }
    )
    source.retention = dict(POLICY)
    return source


def _full_part(part: int) -> Any:
    full = _state({"entries": {"x": {"retest": "f" * 1950}}})
    full.key = BASE if part == 1 else f"{BASE}:part-{part}"
    return full


WRITES: dict[str, dict[str, Any]] = {
    "append": {"append": {"entries": [{"key": "new", "retest_status": "PENDING_BOOT", "retest": "r" * 900}]}},
    "append-merge": {
        "append": {"entries": [{"key": "w-0", "retest": "r" * 900}]},
        "unique_by": {"entries": {"by": "key", "merge": True}},
    },
    "update": {"update": {"entries": [{"match": {"key": "w-1"}, "set": {"retest": "r" * 900}}]}},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(WRITES))
async def test_a_spill_past_ten_full_parts_lands_in_the_eleventh(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    _limits(monkeypatch)
    source = _source()
    parts = [_full_part(p) for p in range(1, 11)]
    eleventh = _state({})
    eleventh.key = f"{BASE}:part-11"
    _sessions(monkeypatch, _Session(source), *(_Session(p) for p in parts), _Session(eleventh))  # type: ignore[no-untyped-call]

    out = await shared_state_service.upsert_state(
        user_id=str(uuid.uuid4()),
        key="w",
        writer=COMPANY_AGENT,
        is_company_managed=True,
        **WRITES[kind],
    )

    assert out["spilled_to"] == f"{BASE}:part-11"
    assert out["overflow_rolled_to"] == f"{BASE}:part-11"
    moved = eleventh.value["entries"]
    assert len(moved) == 1 and next(iter(moved.values())) == {"retest": "r" * 900}
    pointers = [e["retest"] for e in out["value"]["entries"]]
    assert any(p.startswith(f"{OVERFLOW_POINTER}{BASE}:part-11/entries/") for p in pointers)
    assert shared_state_service.value_size(source.value) <= MAX_CHARS
    for p in parts:
        assert p.value == {"entries": {"x": {"retest": "f" * 1950}}}


@pytest.mark.asyncio
async def test_every_part_full_is_refused_as_the_overflow_s_not_the_source_s(monkeypatch: pytest.MonkeyPatch) -> None:
    _limits(monkeypatch)
    monkeypatch.setattr(shared_state_service, "OVERFLOW_MAX_PARTS", 3)
    source = _source()
    stored = dict(source.value)
    parts = [_full_part(p) for p in range(1, 4)]
    _sessions(monkeypatch, _Session(source), *(_Session(p) for p in parts))  # type: ignore[no-untyped-call]

    with pytest.raises(ValueError) as refused:
        await shared_state_service.upsert_state(
            user_id=str(uuid.uuid4()),
            key="w",
            writer=COMPANY_AGENT,
            is_company_managed=True,
            **WRITES["append"],
        )

    message = str(refused.value)
    assert "could not move 1 field(s) to its overflow key" in message
    assert f"{BASE}:part-3" in message
    assert f"stored before this write: {shared_state_service.value_size(stored)} characters" in message
    # The refusal is raised before the source's commit; no part took the fields.
    for p in parts:
        assert p.value == {"entries": {"x": {"retest": "f" * 1950}}}


def test_the_hard_limit_refusal_names_the_stored_size(monkeypatch: pytest.MonkeyPatch) -> None:
    _limits(monkeypatch)
    message = shared_state_service.size_limit_refusal(10, {"entries": ["x" * 2010]})
    assert message is not None
    assert "(stored now: 10)" in message
    assert "hard limit" in message
