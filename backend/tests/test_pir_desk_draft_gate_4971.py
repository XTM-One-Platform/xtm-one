"""#4971: the PIR desk's draft validation is a fleet catalog gate the level and the pins decide.

Before, every staged draft got a ``needs_human`` card from a prompt rule, whatever the
fleet's autonomy level, and each run opened a new draft (and a new card) on the same
standing case. Pinned here without a database:

- the PIR desk and the generic CTEM loop declare ``pir.draft_validation`` (impact low: a
  filing into the standing case) and ``pir.draft_validation.high`` (impact high: a
  detection, an indicator pattern or a hunt rule), both offering ``apply_opencti_draft``;
- at Medium the low row runs alone and the high row waits; a ``wait`` pin files a card at
  Autonomous, a ``run`` pin applies alone at Full human gates;
- the staging prompts read the gate instead of always asking, select the stored draft with
  ``use_opencti_draft`` (one rolling draft per standing case) and re-evaluate the cards an
  earlier build left open, once, never answering one silently;
- the seed stores both rows on the fleet, so the Gates page (Approval tab) lists them.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS
from app.agents.builtin_fleet_docs import (
    BUILTIN_FLEET_STRUCTURED,
    GATE_OFFERED_TOOLS,
    OPENCTI_PIR_DESK_STRUCTURED,
    PIR_DRAFT_GATE_KEYS,
    PIR_DRAFT_VALIDATION_GATE,
    PIR_DRAFT_VALIDATION_HIGH_GATE,
)
from app.agents.builtin_fleets import CTEM_LOOP_SLUG
from app.agents.fleet_seed import _seed_approval_gates
from app.services.fleet_autonomy import effective_gates, gate_catalog, gate_tool_names

_STAGING_RUNS = ("PIR match created", pir.REPORT_CONTAINED, pir.FOLLOWUP_DUE)
_DESK_RUNS = (*_STAGING_RUNS, "Weekly PIR answer", "Half-year threat landscape", "Stale indicator clean-up")


def _seeded(name: str) -> dict[str, Any]:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name)


def _flat(name: str) -> str:
    return _seeded(name)["prompt"].replace("\n", " ")


def _rows(gates: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {g["key"]: g for g in gates if g.get("key") in PIR_DRAFT_GATE_KEYS}


def _waits(level: str, gates: list[dict[str, Any]], pins: dict[str, str] | None = None) -> dict[str, bool]:
    effective = effective_gates(gates, None, pins=pins)
    return {e["key"]: e["gated"] for e in gate_catalog(level, effective) if e["key"] in PIR_DRAFT_GATE_KEYS}


@pytest.mark.parametrize("structured", [OPENCTI_PIR_DESK_STRUCTURED, BUILTIN_FLEET_STRUCTURED[CTEM_LOOP_SLUG]])
def test_the_desk_and_the_loop_declare_both_rows_with_their_impact(structured: dict[str, Any]) -> None:
    rows = _rows(structured["gates"])
    assert set(rows) == set(PIR_DRAFT_GATE_KEYS)
    assert rows[PIR_DRAFT_VALIDATION_GATE]["impact"] == "low"
    assert rows[PIR_DRAFT_VALIDATION_HIGH_GATE]["impact"] == "high"
    for row in rows.values():
        assert row["module"] == "opencti" and row["approver"] == "Fleet manager"
        # A decision, never a tool pause (#1675).
        assert "tools" not in row


def test_both_rows_offer_apply_opencti_draft() -> None:
    for key in PIR_DRAFT_GATE_KEYS:
        assert GATE_OFFERED_TOOLS[key] == ("apply_opencti_draft",)
    assert "apply_opencti_draft" in gate_tool_names(BUILTIN_FLEET_STRUCTURED[CTEM_LOOP_SLUG]["gates"])


def test_at_medium_a_low_impact_draft_runs_alone_and_a_high_impact_draft_waits() -> None:
    gates = BUILTIN_FLEET_STRUCTURED[CTEM_LOOP_SLUG]["gates"]
    assert _waits("medium", gates) == {PIR_DRAFT_VALIDATION_GATE: False, PIR_DRAFT_VALIDATION_HIGH_GATE: True}
    assert _waits("full_gates", gates) == dict.fromkeys(PIR_DRAFT_GATE_KEYS, True)
    assert _waits("low", gates) == dict.fromkeys(PIR_DRAFT_GATE_KEYS, False)
    assert _waits("autonomous", gates) == dict.fromkeys(PIR_DRAFT_GATE_KEYS, False)


def test_pins_move_the_draft_gate_either_way() -> None:
    gates = BUILTIN_FLEET_STRUCTURED[CTEM_LOOP_SLUG]["gates"]
    assert _waits("autonomous", gates, {PIR_DRAFT_VALIDATION_GATE: "wait"})[PIR_DRAFT_VALIDATION_GATE] is True
    assert _waits("full_gates", gates, {PIR_DRAFT_VALIDATION_GATE: "run"})[PIR_DRAFT_VALIDATION_GATE] is False


@pytest.mark.parametrize("slug", [CTEM_LOOP_SLUG])
def test_the_seed_stores_both_rows_so_the_gates_page_lists_them(slug: str) -> None:
    fleet: Any = SimpleNamespace(approval_gates=None, approval_pins={PIR_DRAFT_VALIDATION_GATE: "wait"})
    _seed_approval_gates(fleet, BUILTIN_FLEET_STRUCTURED[slug])
    keys = [g["key"] for g in fleet.approval_gates]
    # #4968: the hunt hits triage row follows the two draft rows.
    assert keys[-3:-1] == list(PIR_DRAFT_GATE_KEYS)
    # A pin survives the seed upgrade.
    _seed_approval_gates(fleet, BUILTIN_FLEET_STRUCTURED[slug])
    assert fleet.approval_pins == {PIR_DRAFT_VALIDATION_GATE: "wait"}


@pytest.mark.parametrize("name", _STAGING_RUNS)
def test_a_staging_run_reads_the_gate_instead_of_always_asking(name: str) -> None:
    flat = _flat(name)
    gate = flat.index(f"The validation of a draft is the fleet gate {PIR_DRAFT_VALIDATION_GATE}")
    item = flat.index("whose gate waits gets one approval work item keyed")
    assert gate < item
    assert PIR_DRAFT_VALIDATION_HIGH_GATE in flat
    # #6167: the platform derives the key from the draft, the agent never picks it.
    assert "The platform derives the key from the draft's own content" in flat
    assert "never from your choice" in flat
    # #7532: the TLP level never picks the gate.
    assert "whatever the TLP level of its content" in flat and "TLP:GREEN" not in flat
    # The marking check stays first; runs alone: applied, recorded with the derived key, counted, no card.
    assert "Once the marking check says no downgrade, call apply_opencti_draft" in flat
    assert "record it on the case with the gate key the answer names, count it in drafts_applied" in flat
    assert "file no approval item for it" in flat
    # Waits: the card names the derived gate and the level (or the pin).
    assert "names that derived gate key and the fleet level that made it wait" in flat
    assert "whose gate waits gets one approval work item keyed" in flat
    orchestrator = next(a for a in pir.PIR_DESK_AGENTS if a["slug"] == pir.ORCHESTRATOR)
    assert "drafts_applied" in orchestrator["output_schema"]["properties"]


@pytest.mark.parametrize("name", _DESK_RUNS)
def test_every_desk_run_keeps_one_rolling_draft_per_standing_case(name: str) -> None:
    flat = _flat(name)
    rolling = flat.index("One rolling draft per standing case")
    assert "select it with use_opencti_draft before any write into that case" in flat
    assert rolling < flat.index("Answer with the run JSON")
    # The under-decision rule of #4946 still wins: only an extendable draft is selected.
    assert "its approval item waits for a person, or it has none" in flat


@pytest.mark.parametrize("name", _DESK_RUNS)
def test_cards_left_open_by_an_earlier_build_are_re_evaluated_once_under_the_gate(name: str) -> None:
    flat = _flat(name)
    assert f"re-evaluate each open, unanswered card under {pir.DRAFT_APPROVAL_PREFIX} once under the fleet gate" in flat
    assert f"'{pir.DRAFT_APPLIED_BY_GATE_RESULT}'" in flat
    assert "leave the card open with one note naming the gate key and the level" in flat
    assert "A card a person answered is the Gate answered run's, never yours" in flat


def test_the_persona_states_the_gate_and_the_rolling_draft() -> None:
    from app.agents.seed import SEED_DATA_DIR

    text = (SEED_DATA_DIR / "agent_persona" / f"{pir.ORCHESTRATOR}.md").read_text(encoding="utf-8")
    assert "`pir.draft_validation`" in text and "`pir.draft_validation.high`" in text
    # #6167: the key is derived by the platform, never stated as the agent's own choice.
    assert "The platform derives which one from the draft's own content" in text
    assert "whatever the TLP level of its content" in text and "above TLP:GREEN" not in text
    assert "as the Fleet autonomy level block states it" not in text
    assert "**One rolling draft per standing case**" in text
    assert "only when a person validates the draft" not in text
