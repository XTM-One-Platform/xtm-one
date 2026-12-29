# SPDX-License-Identifier: Apache-2.0

"""#5680 fixes 5 to 8: a PIR desk draft card serves, at read time, the cases it does not name.

5. The open case of its ``ctem_signal_id``.
6. A "wait for scoping" option is dropped once every case served has its scoping verdict.
7. The open cases keyed ``<kind>:threat/opencti:<id>`` on the threats it names
   (``payload.threat_ids``, else the OpenCTI ids of its payload, ask and text), in order.
8. "No CTEM case" only when none is served, with the reason the platform knows.

Nothing is written to the card.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item_ctem_case as ctem_case
from app.services import work_item_pir_desk_cards
from app.services.ctem.decisions import gate_order as ctem_gate_order

DRAFT = "9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
DRAFT_KEY = f"opencti:pir-desk:approval:draft:{DRAFT}"
STANDING = "3b2a1c0d-9e8f-4a7b-8c6d-5e4f3a2b1c0d"
T1 = "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b"
T2 = "a0b1c2d3-e4f5-4a6b-9c7d-8e9f0a1b2c3d"
C1 = uuid.UUID("6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f")
C2 = uuid.UUID("7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d")
OPENCTI = "https://cti.example.test"


def _case(case_id: uuid.UUID, threat: str, state: str = "validating", resolution: str | None = None) -> Any:
    return SimpleNamespace(
        id=case_id, keys=[f"manual:threat/opencti:{threat}"], state=state, resolution_kind=resolution
    )


def _signal(state: str, ref: str = T1) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), state=state, subject_ref=ref, case_id=None)


def _filing_card(text: str) -> dict[str, Any]:
    return {
        "id": "w1",
        "correlation_key": DRAFT_KEY,
        "needs_human": True,
        "description": text,
        "payload": {"case_id": STANDING, "ctem_case_ids": [], "pir_id": "pir-1"},
    }


# -- 7. the threats a card names ---------------------------------------------------------------------


def test_the_threat_ids_of_a_filing_card_come_from_its_text_in_order() -> None:
    card = _filing_card(f"Files a report about {T1} and {T2} into the standing case {STANDING}.")
    assert ctem_case.card_threat_ids(card) == [T1, T2]


def test_the_stamped_threat_ids_win_over_the_text() -> None:
    card = _filing_card(f"About {T1}.")
    card["payload"]["threat_ids"] = [T2.upper()]
    assert ctem_case.card_threat_ids(card) == [T2]


def test_the_draft_the_item_the_pir_and_the_signal_are_no_threat() -> None:
    signal = str(uuid.uuid4())
    card = {
        "id": "4c5d6e7f-8a9b-4c0d-9e1f-2a3b4c5d6e7f",
        "correlation_key": DRAFT_KEY,
        "description": f"draft {DRAFT}, item 4c5d6e7f-8a9b-4c0d-9e1f-2a3b4c5d6e7f, signal {signal}",
        "payload": {"ctem_signal_id": signal, "case_id": STANDING},
    }
    assert ctem_case.card_threat_ids(card) == []


def test_a_threat_case_key_names_its_threat() -> None:
    assert work_item_pir_desk_cards.threat_of_key(f"manual:threat/opencti:{T1.upper()}") == T1
    assert work_item_pir_desk_cards.threat_of_key("cve:CVE-2024-1") is None
    assert work_item_pir_desk_cards.threat_key_tail(T1) == f"threat/opencti:{T1}"
    assert work_item_pir_desk_cards.threat_of_key(f"manual:{work_item_pir_desk_cards.threat_key_tail(T1)}") == T1


# -- 5 and 7. what a card serves --------------------------------------------------------------------


def test_a_card_naming_t1_with_an_open_case_and_t2_with_none_serves_c1() -> None:
    derived = ctem_case.derive_from([T1, T2], None, [_case(C1, T1)], [])
    assert derived.case_ids == [C1] and derived.reason is None


def test_two_threats_with_open_cases_are_served_in_the_order_named() -> None:
    derived = ctem_case.derive_from([T2, T1], None, [_case(C1, T1), _case(C2, T2)], [])
    assert derived.case_ids == [C2, C1]


def test_the_signal_case_comes_first() -> None:
    signal_case = SimpleNamespace(id=C2, state="analyzing", keys=[], resolution_kind=None)
    derived = ctem_case.derive_from([T1], signal_case, [_case(C1, T1)], [])
    assert derived.case_ids == [C2, C1]


def test_a_closed_case_is_never_served_and_says_why() -> None:
    derived = ctem_case.derive_from([T1], None, [_case(C1, T1, "resolved", "not_relevant")], [])
    assert (derived.case_ids, derived.reason, derived.resolution) == ([], "case_closed", "not_relevant")


# -- 8. the reason ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("states", "reason"),
    [(["to_validate"], "scoping_pending"), (["watchlist"], "below_relevance_bar"), ([], "no_case_yet")],
)
def test_the_reason_of_a_card_with_no_open_case(states: list[str], reason: str) -> None:
    derived = ctem_case.derive_from([T1], None, [], [_signal(s) for s in states])
    assert derived.reason == reason


def test_a_card_naming_no_threat_says_so() -> None:
    assert ctem_case.derive_from([], None, [], []).reason == "no_threat_named"


def test_no_ctem_case_carries_the_reason_and_is_never_shown_when_a_case_is_served() -> None:
    card = _filing_card(f"About {T1}.")
    none = ctem_case.Derived(reason="scoping_pending")
    assert ctem_case.no_case_block(card, [], OPENCTI, none) == {
        "pir_id": "pir-1",
        "pir_url": f"{OPENCTI}/dashboard/pirs/pir-1",
        "reason": "scoping_pending",
    }
    assert ctem_case.no_case_block(card, [], OPENCTI, ctem_case.Derived(case_ids=[C1])) is None


async def test_derived_leads_follow_the_named_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: False))

    async def seen(case_id: uuid.UUID, _user: object) -> dict[str, Any]:
        return {"title": str(case_id), "scoping": {"verdict": "unproven"}}

    leads = await ctem_case.readable_cases(_filing_card(f"About {T1}."), object(), seen, derived=[C1])
    assert [(lead["id"], lead["scoping_verdict"]) for lead in leads] == [(str(C1), "unproven")]


async def test_an_explicit_link_derives_nothing() -> None:
    card = {"correlation_key": DRAFT_KEY, "payload": {"ctem_case_id": str(C1)}}
    assert await ctem_case.derived_cases(card) is None
    assert await ctem_case.derived_cases({"correlation_key": "dev:x", "payload": {}}) is None


# -- 7. the card is listed in the case's pending decisions -------------------------------------------


async def test_a_filing_card_is_listed_on_the_threat_case(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item as work_item_service

    card = {**_filing_card(f"About {T1} and {T2}."), "title": "Approve the draft", "created_at": "2026-12-15T10:00Z"}

    async def listed(**_kw: Any) -> list[dict[str, Any]]:
        return [card]

    async def derived(item: dict[str, Any], db: Any = None) -> ctem_case.Derived:
        assert item is card
        return ctem_case.Derived(case_ids=[C1, C2])

    monkeypatch.setattr(work_item_service, "list_work_items", listed)
    monkeypatch.setattr(ctem_case, "derived_cases", derived)
    for case in (C1, C2):
        found = await ctem_gate_order._open_pir_desk_cards(str(case), user_id="u", fixed_version=None)
        assert [row["work_item_id"] for row in found] == ["w1"]
    assert await ctem_gate_order._open_pir_desk_cards(str(uuid.uuid4()), user_id="u", fixed_version=None) == []


# -- 6. the stale scoping wait ------------------------------------------------------------------------

ASK: dict[str, Any] = {
    "question": "Validate this draft into the live data?",
    "options": [
        {"key": "validate", "label": "Validate", "effect": "Applies the draft."},
        {"key": "wait", "label": "Wait for scoping", "effect": "Keeps the draft until the CTEM scoping verdict."},
        {"key": "discard", "label": "Discard", "effect": "Deletes the draft."},
    ],
    "recommendation": "wait",
}


def test_wait_for_scoping_is_dropped_once_every_case_has_its_verdict() -> None:
    lead = {"id": str(C1), "pending": False, "scoping_verdict": "proven affected"}
    out = ctem_case.without_concluded_scoping_wait(ASK, [lead])
    assert out is not None
    assert [o["key"] for o in out["options"]] == ["validate", "discard"]
    assert "recommendation" not in out
    assert [o["key"] for o in ASK["options"]] == ["validate", "wait", "discard"]  # never written


def test_wait_for_scoping_stays_while_a_case_has_no_verdict() -> None:
    leads = [
        {"id": str(C1), "pending": False, "scoping_verdict": "unproven"},
        {"id": str(C2), "pending": False, "scoping_verdict": None},
    ]
    assert ctem_case.without_concluded_scoping_wait(ASK, leads) is ASK
    assert ctem_case.without_concluded_scoping_wait(ASK, []) is ASK
