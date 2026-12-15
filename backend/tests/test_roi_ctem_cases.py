"""A CTEM case taken to a decision counts once, under its own case type (#3251, pure)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.models.ctem_signal import TRIGGER_PATHS
from app.services import roi, roi_records
from app.services.roi_records import (BUILTIN_FLEET_ROI_DECLARATIONS,
                                      COUNT_PER_WORK_ITEM,
                                      SELECT_CTEM_CASE_DECIDED,
                                      ResolvedDeclaration, ctem_case_decision,
                                      ctem_case_id_of, validate_declaration,
                                      work_item_selector_error)

_DECL = ResolvedDeclaration(
    unit=roi.CTEM_CASE_UNIT, count_mode=COUNT_PER_WORK_ITEM, count_path=SELECT_CTEM_CASE_DECIDED
)


def _case(path: str = "new_vulnerability", state: str = "resolved") -> SimpleNamespace:
    return SimpleNamespace(trigger_path=path, state=state)


def test_every_trigger_path_has_its_own_case_unit_in_the_catalog() -> None:
    assert set(roi.CTEM_CASE_STEPS) == set(TRIGGER_PATHS)
    for path in TRIGGER_PATHS:
        assert roi.ctem_case_unit(path) in roi.BASELINES_BY_UNIT
    assert roi.CTEM_CASE_UNIT in roi.BASELINES_BY_UNIT
    assert roi.ctem_case_unit("unknown") == roi.CTEM_CASE_UNIT


def test_vulnerability_and_threat_minutes_are_the_sum_of_their_catalog_steps() -> None:
    vuln = roi.BASELINES_BY_UNIT[roi.ctem_case_unit("new_vulnerability")]
    threat = roi.BASELINES_BY_UNIT[roi.ctem_case_unit("relevant_threat")]
    assert (vuln.manual_min_low, vuln.manual_min_likely, vuln.manual_min_high, vuln.review_min) == (113, 300, 870, 49)
    assert (threat.manual_min_low, threat.manual_min_likely, threat.manual_min_high, threat.review_min) == (
        140,
        370,
        870,
        61,
    )
    assert vuln.name == "Vulnerability case taken to a decision"
    assert threat.name == "Threat case taken to a decision"
    assert "assumption" in vuln.minutes_label
    assert "cve_assessed" in vuln.minutes_source


@pytest.mark.parametrize("state", sorted(roi_records.CTEM_DECIDED_STATES))
def test_a_decided_case_counts_one_unit_of_its_type(state: str) -> None:
    assert ctem_case_decision(_case("relevant_threat", state), _DECL) == (roi.ctem_case_unit("relevant_threat"), 1)


@pytest.mark.parametrize("state", ["new", "analyzing", "waiting_decision"])
def test_an_undecided_case_counts_nothing(state: str) -> None:
    assert ctem_case_decision(_case(state=state), _DECL)[1] == 0


def test_a_merged_away_case_counts_nothing() -> None:
    assert ctem_case_decision(None, _DECL) == (roi.CTEM_CASE_UNIT, 0)


def test_the_case_id_is_read_from_the_case_item_key_only() -> None:
    cid = uuid.uuid4()
    assert ctem_case_id_of(f"ctem:f1:case:{cid}") == cid
    assert ctem_case_id_of(f"ctem:f2:case:{cid}") == cid
    assert ctem_case_id_of("dev:xtm-one-3251") is None
    assert ctem_case_id_of(None) is None
    assert ctem_case_id_of(f"ctem:f1:case:{cid}:evidence") is None


def test_the_selector_is_valid_and_the_ctem_loop_fleet_ships_it() -> None:
    assert work_item_selector_error(SELECT_CTEM_CASE_DECIDED) is None
    shipped = BUILTIN_FLEET_ROI_DECLARATIONS["ctem-loop"]
    assert shipped["count_mode"] == COUNT_PER_WORK_ITEM
    assert shipped["count_path"] == SELECT_CTEM_CASE_DECIDED
    assert shipped["unit"] in roi.BASELINES_BY_UNIT
    validate_declaration(
        subject_type=roi_records.SUBJECT_FLEET,
        unit=shipped["unit"],
        count_mode=shipped["count_mode"],
        count_path=shipped["count_path"],
        units_per_count=1,
        known=set(roi.BASELINES_BY_UNIT),
    )
