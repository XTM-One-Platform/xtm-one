# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#5694: the unlinked PIR desk draft cards of a pending-decisions read are derived together.

One session and a bounded number of statements per ``_open_pir_desk_cards`` call, whatever
the number of unlinked cards; each card keeps the cases it would serve read alone (#5680).
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.services import work_item_ctem_case as ctem_case
from app.services.ctem.decisions import gate_order as ctem_gate_order

T1 = "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b"
T2 = "a0b1c2d3-e4f5-4a6b-9c7d-8e9f0a1b2c3d"
C1 = uuid.UUID("6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f")
C2 = uuid.UUID("7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d")
C3 = uuid.UUID("8b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e")


def _card(n: int, text: str, **payload: Any) -> dict[str, Any]:
    return {
        "id": f"w{n}",
        "correlation_key": f"opencti:pir-desk:approval:draft:{uuid.UUID(int=n + 1)}",
        "needs_human": True,
        "title": f"card {n}",
        "description": text,
        "created_at": "2026-12-15T10:00Z",
        "payload": {"pir_id": "pir-1", **payload},
    }


def _case(case_id: uuid.UUID, keys: list[str], state: str = "validating") -> Any:
    return SimpleNamespace(id=case_id, keys=keys, state=state, resolution_kind=None)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _Store:
    """A session stand-in answering every signal read and every case read with its whole table."""

    def __init__(self, signals: list[Any], cases: list[Any]) -> None:
        self.signals = signals
        self.cases = cases
        self.statements = 0
        self.sessions = 0

    async def execute(self, statement: Any) -> _Result:
        self.statements += 1
        entity = statement.column_descriptions[0]["entity"]
        return _Result(self.signals if entity is CtemSignal else self.cases if entity is CtemCase else [])

    async def get(self, *_args: Any) -> Any:
        raise AssertionError("one statement per table, never a get per card")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    from app.core import database
    from app.services import organizations

    held = _Store([], [])

    @asynccontextmanager
    async def session() -> Any:
        held.sessions += 1
        yield held

    async def primary(_db: Any) -> Any:
        return SimpleNamespace(id=None)

    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(organizations, "get_primary", primary)
    return held


def _listing(monkeypatch: pytest.MonkeyPatch, cards: list[dict[str, Any]]) -> None:
    from app.services import work_item as work_item_service

    async def listed(**_kw: Any) -> list[dict[str, Any]]:
        return cards

    monkeypatch.setattr(work_item_service, "list_work_items", listed)


async def _read(case_id: uuid.UUID) -> list[str]:
    found = await ctem_gate_order._open_pir_desk_cards(str(case_id), user_id="u", fixed_version=None)
    return [row["work_item_id"] for row in found]


@pytest.mark.parametrize("count", [1, 2, 25, 200])
async def test_the_statement_count_does_not_grow_with_the_unlinked_cards(
    monkeypatch: pytest.MonkeyPatch, store: _Store, count: int
) -> None:
    signal = uuid.uuid4()
    store.signals = [SimpleNamespace(id=signal, state="scoped", subject_kind="threat", subject_ref=T1, case_id=C3)]
    store.cases = [_case(C1, [f"manual:threat/opencti:{T1}"]), _case(C3, [])]
    cards = [_card(n, f"About {T1}.", ctem_signal_id=str(signal)) for n in range(count)]
    _listing(monkeypatch, cards)
    assert await _read(C1) == [card["id"] for card in cards]
    assert store.sessions == 1
    assert store.statements <= 3


async def test_each_card_keeps_only_its_own_cases(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    store.cases = [_case(C1, [f"manual:threat/opencti:{T1}"]), _case(C2, [f"manual:threat/opencti:{T2}"])]
    linked = _card(9, "names its case", ctem_case_ids=[str(C2)])
    _listing(monkeypatch, [_card(1, f"About {T1}."), _card(2, f"About {T2}."), linked])
    assert await _read(C1) == ["w1"]
    store.statements = store.sessions = 0
    assert await _read(C2) == ["w2", "w9"]
    assert store.sessions == 1


async def test_a_page_with_no_unlinked_card_reads_nothing(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    _listing(monkeypatch, [_card(1, "names its case", ctem_case_id=str(C1))])
    assert await _read(C1) == ["w1"]
    assert (store.sessions, store.statements) == (0, 0)


async def test_an_unreadable_store_lists_no_derived_card(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    async def broken(_statement: Any) -> _Result:
        raise RuntimeError("store down")

    monkeypatch.setattr(store, "execute", broken)
    _listing(monkeypatch, [_card(1, f"About {T1}."), _card(2, "linked", ctem_case_id=str(C1))])
    assert await _read(C1) == ["w2"]


async def test_the_batch_answers_what_a_card_read_alone_answers(store: _Store) -> None:
    store.signals = [
        SimpleNamespace(id=uuid.uuid4(), state="to_validate", subject_kind="threat", subject_ref=T2, case_id=None)
    ]
    store.cases = [_case(C1, [f"manual:threat/opencti:{T1}"], state="resolved")]
    cards = [_card(1, f"About {T1}."), _card(2, f"About {T2}."), _card(3, "names nothing")]
    batch = ctem_case.DerivedBatch(cards)
    together = [await ctem_case.derived_cases(card, batch) for card in cards]
    alone = [await ctem_case.derived_cases(card) for card in cards]
    assert together == alone
    assert [d.reason if d is not None else None for d in together] == [
        "case_closed",
        "scoping_pending",
        "no_threat_named",
    ]
