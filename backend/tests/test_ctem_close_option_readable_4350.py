"""#4350: the proposed close option writes words only, never the asset record id, so held cards stay readable."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.work_item import WorkItem
from app.services import ctem_case_asset_retire as retire
from app.services import ctem_case_drift_declared as drift
from app.services.decision_ask import unreadable_reasons
from app.services.work_item_ask_backfill import card_unreadable
from tests.test_ctem_case_proposed_close_4194 import (
    ASK,
    HOST,
    _case,
    _database,
    _declared,
    _gate,
    _holds,
    _item,
    _org,
)

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
RECORD = "3f2b8c1e-9a4d-4b7e-8c21-5d6e7f809a1b"


def _archived_reason() -> str:
    return retire._reason(
        retire.Retirement(retire.ARCHIVED, RECORD, "github", "inactive"), "cookie in o/r", read_at=NOW
    )


def _readable(option: dict[str, str]) -> bool:
    return not unreadable_reasons(option["label"]) and not unreadable_reasons(option["effect"])


# ── pure ────────────────────────────────────────────────────────────────


def test_the_archived_reason_names_the_record_but_the_option_does_not() -> None:
    reason = _archived_reason()
    assert RECORD in reason
    option = retire.close_option(evidence=retire.ARCHIVED, reason=reason, resolution=retire.RESOLUTION)
    assert _readable(option)
    assert RECORD not in option["effect"]
    assert option["effect"].endswith("asset archived: cookie in o/r")


def test_a_reason_still_unreadable_falls_back_to_the_evidence() -> None:
    option = retire.close_option(
        evidence=retire.ARCHIVED, reason=f"asset archived: repo {RECORD}", resolution=retire.RESOLUTION
    )
    assert _readable(option) and option["effect"].endswith(retire.ARCHIVED)


def test_a_spoiled_close_option_is_rewritten_once_from_the_payload() -> None:
    spoiled_option = {
        "key": retire.PROPOSED_CLOSE_OPTION,
        "label": "Close: asset archived",
        "effect": f"Resolves the case not exposed, its other decisions cancelled. {_archived_reason()}",
    }
    spoiled = {**ASK, "options": [*ASK["options"], spoiled_option], "recommendation": retire.PROPOSED_CLOSE_OPTION}
    assert card_unreadable(spoiled)
    payload = {
        retire.PROPOSED_CLOSE_PAYLOAD: {
            "evidence": retire.ARCHIVED,
            "reason": _archived_reason(),
            "resolution": retire.RESOLUTION,
        }
    }
    repaired = retire.repaired_close_ask(spoiled, payload)
    assert repaired is not None and not card_unreadable(repaired)
    assert [o["key"] for o in repaired["options"]] == ["A", "B", retire.PROPOSED_CLOSE_OPTION]
    assert repaired["recommendation"] == retire.PROPOSED_CLOSE_OPTION
    # Idempotent: a repaired card is never rewritten again.
    assert retire.repaired_close_ask(repaired, payload) is None
    # No proposed close in the payload: nothing to rebuild from.
    assert retire.repaired_close_ask(spoiled, {}) is None


# ── the sweeps, on PostgreSQL ───────────────────────────────────────────


async def _archived_case(session: Any) -> tuple[uuid.UUID, uuid.UUID]:
    org = await _org(session)
    session.add(
        OrganizationAssetRecord(
            organization_id=org,
            source="github",
            external_id="789",
            name="old-ci",
            name_key=retire.subject_key("old-ci"),
            category="source_code",
            fields={"name": "old-ci", "category": "source_code", "status": "inactive", "tags": ["archived"]},
        )
    )
    case = await _case(session, org, subject="old-ci", path="stale_asset", dedupe_key=f"d-{uuid.uuid4().hex}")
    gate = _gate(case.id)
    session.add(gate)
    await session.commit()
    return case.id, gate.id


@pytest.mark.integration
async def test_the_archived_sweep_keeps_the_held_card_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    _holds(monkeypatch)
    async with _database() as sessions:
        async with sessions() as session:
            _case_id, gate_id = await _archived_case(session)
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            item = await _item(session, gate_id)
            assert item.ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION
            assert not card_unreadable(item.ask)
            # The record stays in the payload, where the close path reads it.
            assert "record " in item.payload[retire.PROPOSED_CLOSE_PAYLOAD]["reason"]


@pytest.mark.integration
async def test_the_declared_drift_sweep_keeps_the_held_card_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    _holds(monkeypatch)
    _declared(monkeypatch)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            key = f"surface_drift:attack_surface:{HOST}:new_host"
            case = await _case(session, org, subject=HOST, path="surface_drift", dedupe_key=key)
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            gate_id = gate.id
        async with sessions() as session:
            await drift.close_declared_drift_cases(session, now=NOW)
            await session.commit()
        async with sessions() as session:
            item = await _item(session, gate_id)
            assert item.ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION
            assert not card_unreadable(item.ask)


@pytest.mark.integration
async def test_the_boot_repair_rewrites_a_card_spoiled_before_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    _holds(monkeypatch)
    async with _database() as sessions:
        async with sessions() as session:
            _case_id, gate_id = await _archived_case(session)
        async with sessions() as session:
            await retire.close_retired_asset_cases(session, now=NOW)
            await session.commit()
        async with sessions() as session:
            # What the sweep stored before the fix: the record id in the option's effect.
            item = await _item(session, gate_id)
            close = retire.PROPOSED_CLOSE_OPTION
            options = [
                {**o, "effect": f"{o['effect']} (record {RECORD})"} if o["key"] == close else o
                for o in item.ask["options"]
            ]
            item.ask = {**item.ask, "options": options}
            await session.commit()
        async with sessions() as session:
            assert card_unreadable((await _item(session, gate_id)).ask)
            assert await retire.repair_close_cards(session) == [str(gate_id)]
            await session.commit()
        async with sessions() as session:
            assert not card_unreadable((await _item(session, gate_id)).ask)
            assert await retire.repair_close_cards(session) == []
            kept = await session.get(WorkItem, gate_id)
            assert kept is not None and kept.needs_human is True
            assert kept.ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION
