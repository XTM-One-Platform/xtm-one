# SPDX-License-Identifier: Apache-2.0

"""#5627: every PIR desk draft card shows its CTEM case(s), the draft link, or "No CTEM case".

Pure: the case reader is injected, the work item list is stubbed.
"""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.services import work_item_ctem_case as ctem_case
from app.services.ctem.decisions import gate_order as ctem_gate_order

CASE_A = uuid.UUID("6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f")
CASE_B = uuid.UUID("7a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d")
ALICE = SimpleNamespace(id=uuid.UUID("11111111-2222-4333-8444-555555555555"))
DRAFT = "9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
DRAFT_KEY = f"opencti:pir-desk:approval:draft:{DRAFT}"
OPENCTI = "https://cti.example.test"


@pytest.fixture
def _xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: False))


async def _seen(case_id: uuid.UUID, _user: Any) -> dict[str, Any]:
    return {"title": f"Case {str(case_id)[:4]}", "state": "validating", "priority": "high"}


# --- Which cases an item serves -------------------------------------------------


def test_every_case_of_a_draft_is_named_in_order_without_duplicates() -> None:
    payload = {"ctem_case_ids": [str(CASE_A), "nope", str(CASE_B)], "ctem_case_id": str(CASE_A)}
    assert ctem_case.case_ids_of(DRAFT_KEY, payload) == [CASE_A, CASE_B]


def test_the_explicit_case_link_wins_over_payload_case_id() -> None:
    payload = {"case_id": str(CASE_B), "ctem_case_id": str(CASE_A)}
    assert ctem_case.case_id_of(DRAFT_KEY, payload) == CASE_A
    assert ctem_case.case_ids_of(DRAFT_KEY, payload) == [CASE_A, CASE_B]


def test_a_gate_key_still_names_its_case() -> None:
    assert ctem_case.case_ids_of(f"ctem:validation:{CASE_A}", {}) == [CASE_A]


# --- The case leads --------------------------------------------------------------


async def test_a_draft_serving_two_cases_shows_two_leads(_xtm_one: None) -> None:
    item = {"id": "w", "correlation_key": DRAFT_KEY, "payload": {"ctem_case_ids": [str(CASE_A), str(CASE_B)]}}
    leads = await ctem_case.readable_cases(item, ALICE, _seen)
    assert [lead["id"] for lead in leads] == [str(CASE_A), str(CASE_B)]
    assert all(lead["pending"] is False and lead["title"] for lead in leads)


async def test_a_case_read_that_times_out_still_shows_a_pending_lead(
    _xtm_one: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ctem_case, "READ_TIMEOUT_SECONDS", 0.01)

    async def slow(_case_id: uuid.UUID, _user: Any) -> dict[str, Any]:
        await asyncio.sleep(1)
        return {}

    item = {"id": "w", "correlation_key": DRAFT_KEY, "payload": {"ctem_case_id": str(CASE_A)}}
    lead = await ctem_case.readable_case(item, ALICE, slow)
    assert lead is not None
    assert (lead["id"], lead["pending"], lead["path"]) == (str(CASE_A), True, f"/ctem/cases/{CASE_A}")


async def test_a_rebuilding_view_still_shows_a_pending_lead(_xtm_one: None) -> None:
    async def rebuilding(_case_id: uuid.UUID, _user: Any) -> dict[str, Any]:
        raise ctem_case.CasePendingError("case view rebuilding")

    item = {"id": "w", "correlation_key": DRAFT_KEY, "payload": {"ctem_case_id": str(CASE_A)}}
    lead = await ctem_case.readable_case(item, ALICE, rebuilding)
    assert lead is not None and lead["pending"] is True


async def test_a_case_the_reader_does_not_see_is_left_out(_xtm_one: None) -> None:
    async def hidden(case_id: uuid.UUID, _user: Any) -> dict[str, Any] | None:
        return None if case_id == CASE_B else {"title": "A"}

    item = {"id": "w", "correlation_key": DRAFT_KEY, "payload": {"ctem_case_ids": [str(CASE_A), str(CASE_B)]}}
    leads = await ctem_case.readable_cases(item, ALICE, hidden)
    assert [lead["id"] for lead in leads] == [str(CASE_A)]


# --- The draft link --------------------------------------------------------------


def test_a_draft_card_with_no_links_gets_open_the_draft() -> None:
    ask = {"question": "Approve the draft?"}
    out = ctem_case.with_draft_link(ask, DRAFT_KEY, OPENCTI)
    assert out is not None
    assert out["links"] == [
        {
            "label": "Open the draft",
            "url": f"{OPENCTI}/dashboard/data/import/draft/{DRAFT}",
            "kind": "opencti_draft",
        }
    ]
    assert "links" not in ask  # the stored card is never rewritten: served at read time


def test_the_draft_link_goes_after_the_case_links_and_is_never_doubled() -> None:
    case = {"label": "Open the case", "url": f"https://one.test/ctem/cases/{CASE_A}", "kind": "ctem_case"}
    pr = {"label": "Open the PR", "url": "https://github.com/x/y/pull/1"}
    out = ctem_case.with_draft_link({"question": "q", "links": [case, pr]}, DRAFT_KEY, OPENCTI)
    assert out is not None
    assert [link.get("kind") for link in out["links"]] == ["ctem_case", "opencti_draft", None]
    again = ctem_case.with_draft_link(out, DRAFT_KEY, OPENCTI)
    assert again == out


def test_no_draft_link_on_another_card_or_without_an_opencti_url() -> None:
    ask = {"question": "q"}
    assert ctem_case.with_draft_link(ask, "opencti:pir-desk:followup:hits:r1", OPENCTI) is ask
    assert ctem_case.with_draft_link(ask, DRAFT_KEY, None) is ask


def test_every_case_a_card_names_leads_its_channel_links() -> None:
    ask = ctem_case.with_case_link(
        {"question": "q"}, DRAFT_KEY, {"ctem_case_ids": [str(CASE_A), str(CASE_B)]}, "https://one.test"
    )
    assert [link["url"] for link in ask["links"]] == [
        f"https://one.test/ctem/cases/{CASE_A}",
        f"https://one.test/ctem/cases/{CASE_B}",
    ]


# --- No CTEM case ----------------------------------------------------------------


def test_a_draft_card_with_no_case_says_so_with_its_pir() -> None:
    item = {"correlation_key": DRAFT_KEY, "payload": {"pir_id": "pir-1"}}
    assert ctem_case.no_case_block(item, [], OPENCTI) == {
        "pir_id": "pir-1",
        "pir_url": f"{OPENCTI}/dashboard/pirs/pir-1",
    }


def test_no_case_block_is_never_shown_when_a_case_is_named() -> None:
    hidden_case = {"correlation_key": DRAFT_KEY, "payload": {"ctem_case_id": str(CASE_A)}}
    assert ctem_case.no_case_block(hidden_case, [], OPENCTI) is None
    assert ctem_case.no_case_block({"correlation_key": "dev:x", "payload": {}}, [], OPENCTI) is None


# --- Every case lists the card ---------------------------------------------------


async def test_a_card_serving_two_cases_is_listed_on_each(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item as work_item_service

    card = {
        "id": "w1",
        "correlation_key": DRAFT_KEY,
        "title": "Approve the draft",
        "needs_human": True,
        "payload": {"ctem_case_ids": [str(CASE_A), str(CASE_B)]},
        "created_at": "2026-12-15T10:00:00Z",
    }

    async def listed(**_kw: Any) -> list[dict[str, Any]]:
        return [card]

    monkeypatch.setattr(work_item_service, "list_work_items", listed)
    for case in (CASE_A, CASE_B):
        found = await ctem_gate_order._open_pir_desk_cards(str(case), user_id="u", fixed_version=None)
        assert [row["work_item_id"] for row in found] == ["w1"]
    other = await ctem_gate_order._open_pir_desk_cards(str(uuid.uuid4()), user_id="u", fixed_version=None)
    assert other == []
