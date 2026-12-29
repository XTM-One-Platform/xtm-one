"""#5558 S5: a legacy-keyed fault survivor and the asset card of its injector are one card.

The ctem.one check after S4 found two waiting execution-failure cards for one injector on
one asset: the S4 boot repair's survivor, still under the per-case key and with no asset
recorded, and a card filed since under the asset key (the filing never looked at a per-case
key of another case). And two waiting rule decisions of two cases read the same question in
the waiting list, their titles cut mid-word with "add Add". Here: the boot repair gives the
survivor the asset key and merges the pair, the filing folds into an open card of the same
injector and asset whatever its key, and the rule question names the rule (else the case).
``integration``: CI's integration job is the one with a PostgreSQL service.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import work_item_case_decision_fold as fold
from app.services.builtin_tools import ctem_cases
from app.services.ctem.core import card_leads
from app.services.ctem.decisions import execution_failure_cases
from app.services.ctem.validation import execution_failure_link as link
from tests.test_case_decision_catch_up_5558 import _database, _item, _world

NOW = datetime(2026, 12, 15, 11, 0, tzinfo=UTC)
INJECTOR = "49229430-b5b5-implant"
ASSET = "7ebd9b29-asset"
FORMER = f"{EXECUTION_FAILURE_PREFIX}{INJECTOR}"
ASSET_KEY = f"{FORMER}:asset:{ASSET}"
CASE_A = "5d8f3c2a-1b4e-4a6f-9c7d-2e1f0a9b8c7d"
CASE_B = "7a1e2b3c-4d5e-4f60-8a9b-0c1d2e3f4a5b"


# -- pure ------------------------------------------------------------------------------------------


def test_the_asset_key_is_read_from_every_key_shape() -> None:
    assert link.asset_key(f"{FORMER}:{CASE_A}", {"asset_id": ASSET}) == ASSET_KEY
    assert link.asset_key(FORMER, {"asset_id": ASSET}) == ASSET_KEY
    assert link.asset_key(ASSET_KEY, {}) == ASSET_KEY
    assert link.asset_key(f"{FORMER}:{CASE_A}", {"case_id": CASE_A}) is None
    assert link.asset_key("ctem:validation:x", {"asset_id": ASSET}) is None


def test_the_same_asset_matches_across_cases_never_without_an_asset() -> None:
    new = {"case_id": CASE_B, "asset_id": ASSET}
    assert link.same_asset(ASSET_KEY, new, f"{FORMER}:{CASE_A}", {"case_id": CASE_A, "asset_id": ASSET})
    assert link.same_asset(ASSET_KEY, new, ASSET_KEY, {})
    assert not link.same_asset(ASSET_KEY, new, f"{FORMER}:{CASE_A}", {"case_id": CASE_A})
    assert not link.same_asset(ASSET_KEY, new, f"{FORMER}:{CASE_A}", {"asset_id": "other-host"})
    assert not link.same_asset(f"{EXECUTION_FAILURE_PREFIX}other:asset:{ASSET}", new, ASSET_KEY, {})


def test_a_fault_of_several_cases_says_one_answer_covers_them_once() -> None:
    ask = {"question": "Repair?", "context": "The implant could not start.", "options": []}
    assert link.with_cases_line(ask, 1) is ask
    two: dict[str, Any] = link.with_cases_line(ask, 2)
    assert two["context"] == f"The implant could not start.\n{link.cases_line(2)}"
    three: dict[str, Any] = link.with_cases_line(two, 3)
    assert three["context"].count(card_leads.CASES_LINE_LEAD) == 1 and link.cases_line(3) in three["context"]


def test_an_asset_less_card_joins_the_one_asset_of_its_injector_only() -> None:
    def row(key: str, payload: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(correlation_key=key, payload=payload, waits_for_user_id="u1", user_id="u1")

    def grouped(r: SimpleNamespace) -> tuple[tuple[str, str | None, str], Any]:
        group = link.fault_group(r)
        assert group is not None
        return group, r

    legacy, asset_card = row(f"{FORMER}:{CASE_A}", {"case_id": CASE_A}), row(ASSET_KEY, {"asset_id": ASSET})
    rows = [grouped(legacy), grouped(asset_card)]
    groups = link._with_single_asset(rows)
    assert groups == {(INJECTOR, ASSET, "u1"): [legacy, asset_card]}
    other = row(f"{FORMER}:asset:host-2", {"asset_id": "host-2"})
    groups = link._with_single_asset([*rows, grouped(other)])
    assert groups[(INJECTOR, None, "u1")] == [legacy]


def test_the_rule_question_names_the_rule_else_the_case_and_says_add_once() -> None:
    question, title = ctem_cases.rule_change_texts("Custom Detection 42", "Add quarantine file", "Laptop fleet")
    assert question == 'Apply the response action "Add quarantine file" to the detection rule Custom Detection 42?'
    assert title == "Production change on the detection rule Custom Detection 42: Add quarantine file"
    assert "add Add" not in title
    other_q, _ = ctem_cases.rule_change_texts("Custom Detection 43", "Add quarantine file", "Laptop fleet")
    assert other_q != question
    by_case, _ = ctem_cases.rule_change_texts("3f2a9c1e-77d0-4b1a-9e2f-0a1b2c3d4e5f", "Isolate device", "Laptop fleet")
    assert by_case == 'Apply the response action "Isolate device" to the existing detection rule of case Laptop fleet?'
    _, long_title = ctem_cases.rule_change_texts("Rule " + "word " * 80, "Isolate device", "x")
    assert len(long_title) <= 200 and long_title.endswith(": add Isolate device") and "word…" in long_title
    _, long_action = ctem_cases.rule_change_texts("R1", "Isolate " + "device " * 60, "x")
    assert len(long_action) <= 200 and " devi…" not in long_action
    assert ctem_cases.change_phrase("Quarantine file") == "add Quarantine file"
    assert ctem_cases.change_phrase("add  the block") == "add the block"


def test_the_boot_repair_runs_again_for_s5() -> None:
    assert fold.UPGRADE_REPAIR_VERSION == "5611-5558-3"


# -- PostgreSQL ------------------------------------------------------------------------------------


@pytest.mark.integration
async def test_the_legacy_survivor_and_the_asset_card_merge_into_one_asset_keyed_card() -> None:
    async with _database() as sessions:
        world = await _world(sessions, 2)
        user, cases = world["user"], [str(c) for c in world["cases"]]
        async with sessions() as session:
            survivor = _item(user, f"{FORMER}:{cases[0]}", {"case_id": cases[0], "ctem_case_id": cases[0]}, title="Old")
            survivor.created_at = datetime(2026, 12, 15, 5, 0, tzinfo=UTC)
            fresh = _item(user, ASSET_KEY, {"case_id": cases[1], "asset_id": ASSET}, title="New", text="whole text")
            session.add_all([survivor, fresh])
            await session.commit()
            survivor_id, fresh_id = survivor.id, fresh.id

        async with sessions() as session:
            counts = await fold.repair_case_decisions(session, now=NOW)
            await session.commit()
        assert counts["fault_cards_merged"] == 1 and counts["fault_cards_rekeyed"] == 1

        async with sessions() as session:
            kept = await session.get(WorkItem, survivor_id)
            gone = await session.get(WorkItem, fresh_id)
            assert kept is not None and gone is not None
            assert kept.correlation_key == ASSET_KEY and kept.payload[link.ASSET_ID_KEY] == ASSET
            assert kept.payload[execution_failure_cases.CASE_IDS_KEY] == cases
            assert link.cases_line(2) in kept.ask["context"].splitlines()
            assert kept.needs_human is True and not (kept.payload or {}).get("answer")
            assert gone.status == "cancelled"
            assert [m["text"] for m in kept.payload[link.MERGED_FAULTS_KEY]] == ["whole text"]
            open_faults = (
                await session.execute(
                    select(WorkItem.id).where(
                        WorkItem.correlation_key.like(f"{EXECUTION_FAILURE_PREFIX}%"),
                        WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    )
                )
            ).all()
            assert [r[0] for r in open_faults] == [survivor_id]

        # Idempotent: a second run changes nothing.
        async with sessions() as session:
            again = await fold.repair_case_decisions(session, now=NOW)
            await session.commit()
        assert again["fault_cards_merged"] == 0 and again["fault_cards_rekeyed"] == 0


@pytest.mark.integration
async def test_a_filing_on_the_asset_folds_into_a_per_case_card_that_recorded_it() -> None:
    from app.services import work_item as wi_service
    from app.services.company_managed_writes import person_writer
    from tests.work_item_owner import owner_of

    async with _database() as sessions:
        world = await _world(sessions, 2)
        user, cases = world["user"], [str(c) for c in world["cases"]]
        async with sessions() as session:
            legacy = _item(user, f"{FORMER}:{cases[0]}", {"case_id": cases[0], "asset_id": ASSET}, title="Fault")
            session.add(legacy)
            await session.commit()
            legacy_id = legacy.id
        answer = await wi_service.create_work_item(
            user_id=str(user.id),
            title="Fault",
            description="again",
            writer=person_writer(is_admin=False),
            owner_agent_id=owner_of(user.id),
            correlation_key=f"{FORMER}:{cases[1]}",
            payload={"case_id": cases[1], "asset_id": ASSET},
            dedupe=True,
            dedupe_by="key",
        )
        assert answer["id"] == str(legacy_id) and answer["deduplicated"] is True
        async with sessions() as session:
            kept = await session.get(WorkItem, legacy_id)
            assert kept is not None and kept.correlation_key == ASSET_KEY
            assert kept.payload[execution_failure_cases.CASE_IDS_KEY] == cases


@pytest.mark.integration
async def test_open_rule_decisions_with_the_generic_question_are_reworded_once() -> None:
    async with _database() as sessions:
        world = await _world(sessions, 1)
        user, case = world["user"], str(world["cases"][0])
        async with sessions() as session:
            decision = _item(
                user,
                ctem_cases.production_change_rule_key("Custom Detection 42"),
                {"rule_id": "Custom Detection 42", "response_action": "Add quarantine", "ctem_case_id": case},
                title="Production change on a detection rule: add Add quarantine",
            )
            decision.ask = {**(decision.ask or {}), "question": fold.GENERIC_RULE_QUESTION, "recommendation": "apply"}
            session.add(decision)
            await session.commit()
            decision_id = decision.id
        async with sessions() as session:
            assert await fold.reword_rule_decisions(session, now=NOW) == 1
            await session.commit()
        async with sessions() as session:
            kept = await session.get(WorkItem, decision_id)
            assert kept is not None
            assert kept.ask["question"].endswith("to the detection rule Custom Detection 42?")
            assert kept.ask["recommendation"] == "apply" and kept.needs_human is True
            assert kept.title == "Production change on the detection rule Custom Detection 42: Add quarantine"
            assert await fold.reword_rule_decisions(session, now=NOW) == 0
