# SPDX-License-Identifier: Apache-2.0

"""#5680: a PIR desk draft card outside any CTEM case says so, and the desk waits for the case.

1. ``payload.case_id`` on a PIR desk draft card is the OpenCTI standing case, never a CTEM case:
   with no explicit CTEM link it feeds no case lead and the card says "No CTEM case".
2. The desk files no draft approval card for a threat whose signal answer names no case.
3. A ``pir-desk:hunt:`` threat that reaches inventory software by name only opens its case
   (``pir_desk_hunt``, reach unproven, P3), the name-only hops kept as its possible reach.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from app.agents import opencti_pir_desk as desk
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS
from app.core.config import settings
from app.services import work_item_ctem_case as ctem_case
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

CTEM_CASE = uuid.UUID("6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f")
OPENCTI_CASE = "3b2a1c0d-9e8f-4a7b-8c6d-5e4f3a2b1c0d"
DRAFT_KEY = "opencti:pir-desk:approval:draft:9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
OPENCTI = "https://cti.example.test"
THREAT = "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b"
TODAY = date(2026, 12, 15)
WORKSTATIONS = "Employee workstations"


# -- 1. the case lead ------------------------------------------------------------------------------


def test_an_opencti_standing_case_id_is_no_ctem_case_on_a_draft_card() -> None:
    payload = {"case_id": OPENCTI_CASE, "ctem_case_id": None, "ctem_case_ids": [], "pir_id": "pir-1"}
    assert ctem_case.case_ids_of(DRAFT_KEY, payload) == []
    item = {"correlation_key": DRAFT_KEY, "payload": payload}
    assert ctem_case.no_case_block(item, [], OPENCTI) == {
        "pir_id": "pir-1",
        "pir_url": f"{OPENCTI}/dashboard/pirs/pir-1",
    }


def test_the_reported_card_without_a_pir_still_says_no_ctem_case() -> None:
    item = {"correlation_key": DRAFT_KEY, "payload": {"case_id": OPENCTI_CASE, "ctem_case_ids": []}}
    assert ctem_case.no_case_block(item, [], OPENCTI) == {"pir_id": None, "pir_url": None}


async def test_an_opencti_standing_case_id_serves_no_lead(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: False))

    async def _never(_case_id: uuid.UUID, _user: object) -> dict[str, object]:
        raise AssertionError("an OpenCTI case id is never read as a CTEM case")

    item = {"id": "w", "correlation_key": DRAFT_KEY, "payload": {"case_id": OPENCTI_CASE, "ctem_case_ids": []}}
    assert await ctem_case.readable_cases(item, object(), _never) == []


def test_a_hidden_ctem_case_still_suppresses_no_ctem_case() -> None:
    payload = {"case_id": OPENCTI_CASE, "ctem_case_id": str(CTEM_CASE)}
    assert ctem_case.case_ids_of(DRAFT_KEY, payload)[0] == CTEM_CASE
    assert ctem_case.no_case_block({"correlation_key": DRAFT_KEY, "payload": payload}, [], OPENCTI) is None


def test_payload_case_id_still_names_the_case_of_any_other_item() -> None:
    assert ctem_case.case_ids_of("anything", {"case_id": str(CTEM_CASE)}) == [CTEM_CASE]
    assert ctem_case.case_ids_of("opencti:pir-desk:followup:x", {"case_id": str(CTEM_CASE)}) == [CTEM_CASE]


# -- 2. no card before the case --------------------------------------------------------------------


def _seeded(name: str) -> str:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == desk.ORCHESTRATOR and a["name"] == name)["prompt"]


@pytest.mark.parametrize("name", ["PIR match created", desk.REPORT_CONTAINED, desk.FOLLOWUP_DUE])
def test_every_package_prompt_files_no_card_before_the_case(name: str) -> None:
    prompt = _seeded(name)
    for text in (
        "names no case_id (the signal is parked to_validate or watchlist), file no draft approval item",
        "File the approval item only once the signal opens or joins a case",
        "When the signal is discarded, discard the package's content",
        desk.NO_CASE_PENDING_LINE,
    ):
        assert text in prompt, (name, text)


def test_the_draft_card_check_closes_a_card_left_without_a_case() -> None:
    check = desk._DRAFT_CARDS_CHECK
    assert "names no ctem_case_ids or ctem_case_id" in check
    assert "pir-desk:hunt: signal" in check
    assert "status cancelled" in check and "never answered for its owner" in check
    assert desk.NO_CASE_PENDING_LINE in check


# -- 3. the scope gate's hunt rule -----------------------------------------------------------------


def _index() -> pa.PrimaryAssetIndex:
    reacher = pa.Reacher(
        name="LAPTOP-1",
        keys={"laptop-1"},
        products={"safari": "Safari"},
        repository=False,
        os_family="macOS",
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", "LAPTOP-1"))
    return pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile({"primary_assets": [{"name": WORKSTATIONS, "criticality": "high"}]})


def _threat(dedupe: str) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="relevant_threat",
        lens="world",
        subject_kind="threat",
        subject_ref=THREAT,
        subject_label="APT-X",
        source_provider="opencti",
        source_external_id=THREAT,
        evidence={"stix_type": "intrusion-set"},
        threat_software=("Safari 0",),
        threat_lookup="read",
        dedupe_key=dedupe,
    )


def test_a_hunted_threat_reaching_software_by_name_only_opens_its_case() -> None:
    decision = gate.decide(_profile(), _threat(f"pir-desk:hunt:{THREAT}"), primary_assets=_index(), today=TODAY)
    assert decision.outcome == "case"
    assert decision.record["reason_code"] == gate.PIR_DESK_HUNT_CODE
    assert decision.record["reconcile"]["reach"] == "unproven"
    assert decision.severity == "P3"
    assert decision.record["scope"]["name_only_hops"] >= 1


def test_another_threat_with_the_same_reach_still_waits_for_validation() -> None:
    decision = gate.decide(_profile(), _threat(f"listener:{THREAT}"), primary_assets=_index(), today=TODAY)
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reason_params"]["kind"] == "name_only_threat_reach"
