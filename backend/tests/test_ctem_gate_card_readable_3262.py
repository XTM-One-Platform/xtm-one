# SPDX-License-Identifier: Apache-2.0

"""A CTEM gate card the platform completes stays readable (#3262).

``normalize_ask`` refuses an unreadable question, context or option on the
agent's text; ``_complete_case_ask`` then adds platform lines to a gate card.
Those lines are written readable (the exposure proof names its product and
day, never its reference or stored timestamp), and the composed card is
checked again: a platform line a person cannot read is left off with a
warning, so ``get_fleet_health`` never finds ``decision_card_not_readable``
on a card the writer was never told about.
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
from app.services.decision_ask import keep_composed_ask_readable, normalize_ask
from app.services.work_item_ask_backfill import card_unreadable

_HEX_EXPOSURE = {
    "provider": "openaev",
    "kind": "validation",
    "ref": "9f3c2a71b8e4d605",
    "result": "failed",
    "at": "2026-11-30T20:00:00+00:00",
    "evidence_type": "exposure",
    "conclusive": True,
}
_BELOW = {
    "versions": [{"version": "23.01", "asset_count": 1, "status": "below_fixed"}],
    "asset_count": 1,
    "assets_below_fixed": 1,
    "assets_on_fixed": 0,
    "assets_not_comparable": 0,
}
_ASK = {
    "question": "Upgrade the file servers to the fixed release?",
    "context": "The advisory is exploited in the wild.\nThe case is P2 with a 14-day SLA.",
    "options": [
        {"key": "A", "label": "Upgrade", "effect": "Opens the change tickets for the upgrade."},
        {"key": "B", "label": "Defer", "effect": "Keeps the case open and asks again next week."},
    ],
    "recommendation": "A",
}


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


def test_the_exposure_proof_line_names_no_reference_and_no_timestamp() -> None:
    match = matching.version_match(
        _BELOW, product_label="Example NAS", fixed_version="24.09", validations=[_HEX_EXPOSURE]
    )
    proof = next(line for line in version_card.card_lines(match) if line.startswith(card_leads.EXPOSURE_LEAD))
    assert proof == "Exposure proven: conclusive exposure validation by OpenAEV on 30 Nov 2026."
    assert "9f3c2a71b8e4d605" not in proof and "T20:00" not in proof


def test_a_proof_without_provider_or_date_is_counted_not_named() -> None:
    bare = {**_HEX_EXPOSURE, "provider": "", "at": "not a date"}
    match = matching.version_match(_BELOW, product_label="Example NAS", fixed_version="24.09", validations=[bare, bare])
    proof = next(line for line in version_card.card_lines(match) if line.startswith(card_leads.EXPOSURE_LEAD))
    assert proof == "Exposure proven: conclusive exposure validations (2)."


async def test_a_remediation_gate_with_a_hex_ref_is_readable_once_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance: the composed card of ``ctem:remediation:<case>`` is never unreadable."""
    from app.services.ctem.assets import case_versions as ctem_case_versions

    async def _inventory(_db: Any, _case: Any) -> dict[str, Any]:
        return dict(_BELOW)

    monkeypatch.setattr(ctem_case_versions, "for_case", _inventory)
    case = SimpleNamespace(
        id=uuid.uuid4(),
        remediation_kind="upgrade",
        product_label="Example NAS",
        fixed_version="24.09",
        validations=[_HEX_EXPOSURE],
    )
    written = normalize_ask(_ASK)
    completed = await work_item._complete_case_ask(_Db(case), f"ctem:remediation:{case.id}", written)
    readable, warnings = keep_composed_ask_readable(completed, written)
    assert not card_unreadable(readable)
    assert warnings == []
    assert "Exposure proven: conclusive exposure validation by OpenAEV" in readable["context"]


def test_an_unreadable_platform_line_is_left_off_with_a_warning() -> None:
    written = normalize_ask(_ASK)
    composed = {
        **written,
        "context": f"Exposure proven: validation openaev {uuid.uuid4()} at 2026-11-30T20:00:00Z.\n{written['context']}",
    }
    readable, warnings = keep_composed_ask_readable(composed, written)
    assert readable["context"] == written["context"]
    assert not card_unreadable(readable)
    assert len(warnings) == 1 and "left off the card" in warnings[0] and "UUID" in warnings[0]


def test_an_unreadable_platform_option_falls_back_to_the_agents_or_is_dropped() -> None:
    written = normalize_ask(_ASK)
    composed = {
        **written,
        "options": [
            {"key": "A", "label": "Upgrade", "effect": "Runs check 9f3c2a71b8e4d605 first."},
            {"key": "B", "label": "Defer", "effect": "Keeps the case open and asks again next week."},
            {"key": "C", "label": "Scan", "effect": "Scans with scenario 9f3c2a71b8e4d605."},
        ],
    }
    readable, warnings = keep_composed_ask_readable(composed, written)
    assert [o["key"] for o in readable["options"]] == ["A", "B"]
    assert readable["options"][0]["effect"] == "Opens the change tickets for the upgrade."
    assert readable["recommendation"] == "A"
    assert len(warnings) == 2


def test_the_full_context_loses_the_same_lines() -> None:
    written = normalize_ask(_ASK)
    bad = "Exposure proven: validation 9f3c2a71b8e4d605."
    composed = {
        **written,
        "context": f"{bad}\n{written['context']}",
        "context_full": f"{bad}\n{written['context']}\nMore.",
    }
    readable, _ = keep_composed_ask_readable(composed, written)
    assert bad not in readable.get("context_full", "") and "More." in readable["context_full"]


def test_an_ask_the_platform_did_not_change_is_returned_as_is() -> None:
    written = normalize_ask(_ASK)
    assert keep_composed_ask_readable(written, written) == (written, [])
    assert keep_composed_ask_readable(None, None) == (None, [])


def test_an_agent_uuid_in_the_context_is_still_refused() -> None:
    """Regression guard: the agent's own text is refused at write, as before."""
    with pytest.raises(ValueError, match="UUID"):
        normalize_ask({**_ASK, "context": f"Case {uuid.uuid4()} is P2."})
