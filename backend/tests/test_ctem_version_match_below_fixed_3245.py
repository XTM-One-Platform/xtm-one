# SPDX-License-Identifier: Apache-2.0

"""A gate card never says "not known to be vulnerable" over proven exposure (#3245).

An upgrade case whose advisory has a fixed version but no affected range in OpenCTI
is decided by the running versions compared with the fix: an asset below the fixed
release is vulnerable to the advisory it fixes. A conclusive exposure validation is
named as proof. The blind wording stays only when the running side is unknown, or
when nothing compares (#2174, #2980).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item
from app.services.ctem.assets import version_match as matching
from app.services.ctem.core import card_leads
from app.services.ctem.signals import version_card

_BELOW = {
    "versions": [
        {"version": "23.01", "asset_count": 1, "status": "below_fixed"},
        {"version": "24.01", "asset_count": 1, "status": "below_fixed"},
        {"version": "24.08", "asset_count": 1, "status": "below_fixed"},
    ],
    "asset_count": 3,
    "assets_below_fixed": 3,
    "assets_on_fixed": 0,
    "assets_not_comparable": 0,
}
_ON_FIXED = {
    "versions": [{"version": "24.09", "asset_count": 3, "status": "fixed"}],
    "asset_count": 3,
    "assets_below_fixed": 0,
    "assets_on_fixed": 3,
    "assets_not_comparable": 0,
}
_EXPOSURE = {
    "provider": "openaev",
    "kind": "validation",
    "ref": "check-7",
    "result": "failed",
    "at": "2026-11-30T20:00:00+00:00",
    "evidence_type": "exposure",
    "conclusive": True,
}
_NOT_KNOWN = "not known to be vulnerable"


def _text(lines: list[str]) -> str:
    return "\n".join(lines)


def test_running_versions_below_the_fix_are_not_blind_without_an_affected_range() -> None:
    match = matching.version_match(_BELOW, product_label="Example NAS", fixed_version="24.09")
    assert match["blind"] is False
    assert match["fixed_comparison"] == "below" and match["assets_below_fixed"] == 3
    text = _text(version_card.card_lines(match))
    assert card_leads.BLIND_LEAD not in text and _NOT_KNOWN not in text
    assert "Vulnerable by version: 3 asset(s) below the fixed version 24.09 per the asset inventory." in text


def test_a_conclusive_exposure_validation_is_named_as_proof() -> None:
    match = matching.version_match(_BELOW, product_label="Example NAS", fixed_version="24.09", validations=[_EXPOSURE])
    lines = version_card.card_lines(match)
    # Named by product and day, never by its reference or stored timestamp (#3262).
    assert "Exposure proven: conclusive exposure validation by OpenAEV on 30 Nov 2026." in lines
    assert _NOT_KNOWN not in _text(lines)


@pytest.mark.parametrize(
    "entry",
    [
        {**_EXPOSURE, "conclusive": False},
        {**_EXPOSURE, "evidence_type": "validation"},
        {**_EXPOSURE, "result": "inconclusive"},
    ],
    ids=["inconclusive", "detection-test", "not-failed"],
)
def test_only_a_conclusive_exposure_read_proves(entry: dict[str, Any]) -> None:
    assert matching.exposure_proofs([entry]) == []


def test_every_asset_on_the_fix_makes_no_below_fixed_claim() -> None:
    match = matching.version_match(_ON_FIXED, product_label="Example NAS", fixed_version="24.09")
    text = _text(version_card.card_lines(match))
    assert match["blind"] is False and match["fixed_comparison"] == "none_below"
    assert "Vulnerable by version" not in text and "below the fixed version 24.09 per" in text
    assert "Not below the fixed version: no asset below the fixed version 24.09" in text


def test_an_uncompared_asset_leaves_the_card_blind_without_an_affected_range() -> None:
    running = {**_ON_FIXED, "assets_on_fixed": 2, "assets_not_comparable": 1}
    match = matching.version_match(running, product_label="Example NAS", fixed_version="24.09")
    assert match["blind"] is True and "fixed_comparison" not in match


def test_an_unknown_running_version_keeps_the_blind_wording() -> None:
    """Regression guard #2174 / #2980: nothing known on the running side, nothing validated."""
    match = matching.version_match(None, product_label="Example NAS", fixed_version="24.09")
    lines = version_card.card_lines(match)
    assert match["blind"] is True
    assert lines[1] == "Proposed without version matching: running version unknown, affected range unknown."
    assert lines[2] == card_leads.BLIND_ACTION and "upgrade" not in lines[2]


def test_an_unknown_running_version_with_exposure_proof_drops_the_not_known_wording() -> None:
    match = matching.version_match(None, product_label="Example NAS", fixed_version="24.09", validations=[_EXPOSURE])
    text = _text(version_card.card_lines(match))
    assert match["blind"] is True and card_leads.BLIND_LEAD in text
    assert _NOT_KNOWN not in text and "Exposure proven:" in text


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


async def test_the_platform_completed_gate_card_states_the_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import case_versions as ctem_case_versions

    async def _inventory(_db: Any, _case: Any) -> dict[str, Any]:
        return dict(_BELOW)

    monkeypatch.setattr(ctem_case_versions, "for_case", _inventory)
    case = SimpleNamespace(
        id=uuid.uuid4(),
        remediation_kind="upgrade",
        product_label="Example NAS",
        fixed_version="24.09",
        validations=[_EXPOSURE],
    )
    ask = {"question": "Upgrade or defer?", "context": "The case is P1.", "options": [], "recommendation": "A"}
    completed = await work_item._complete_case_ask(_Db(case), f"ctem:remediation:{case.id}", ask)
    context = completed["context"]
    assert context.startswith("The case is P1.\nVersion match: running 23.01 on 1 asset(s)")
    assert "Vulnerable by version: 3 asset(s) below the fixed version 24.09" in context
    assert "Exposure proven: conclusive exposure validation by OpenAEV on 30 Nov 2026." in context
    assert card_leads.BLIND_LEAD not in context and _NOT_KNOWN not in context
