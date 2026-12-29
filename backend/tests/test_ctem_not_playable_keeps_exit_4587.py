# SPDX-License-Identifier: Apache-2.0

"""#4587: a not-playable card short of room keeps the reject and clean-up exit (the completion is cut
first) and never writes an internal "Not shown for room" note into the context the person reads."""

from __future__ import annotations

from typing import Any

from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.decision_ask import MAX_OPTIONS, normalize_ask

_FOUND: dict[str, Any] = {
    "url": "https://aev.example.com/admin/scenarios/3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
    "name": "Browser upgrade validation",
    "techniques_total": 3,
    "techniques_playable": 0,
    "techniques_missing": 3,
    "playable": False,
    "playable_tests": None,
}

_CLEANUP_LABEL = scenario_mod.NOT_PLAYABLE_OPTIONS[2]["label"]
_COMPLETE_LABEL = scenario_mod.NOT_PLAYABLE_OPTIONS[0]["label"]

_OWN = [
    {"key": "notify", "label": "Notify the asset owners", "effect": "Each owner gets the list of their devices."},
    {"key": "window", "label": "Book a maintenance window", "effect": "The upgrade is planned for next week."},
    {"key": "vendor", "label": "Escalate to the vendor", "effect": "The vendor is asked for a fixed build date."},
    {"key": "ticket", "label": "Open a change ticket", "effect": "The change board reviews the upgrade."},
    {"key": "inventory", "label": "Refresh the inventory", "effect": "The device list is read again tomorrow."},
    {"key": "sample", "label": "Pick five pilot devices", "effect": "Five devices are upgraded first."},
]


def _ask(count: int) -> dict[str, Any]:
    return {
        "question": "How should the upgrade be validated?",
        "context": "The inventory shows 14 devices below the fixed release.",
        "options": [dict(o) for o in _OWN[:count]],
        "recommendation": "notify",
    }


def _complete(count: int, *, patch_case: bool) -> dict[str, Any]:
    return scenario_mod.complete_ask(_ask(count), _FOUND, None, "Browser exploit kit", patch_case=patch_case)


def _labels(out: dict[str, Any]) -> list[str]:
    return [o["label"] for o in out["options"]]


def test_patch_card_with_three_agent_options_keeps_the_cleanup_exit_and_cuts_the_completion() -> None:
    out = _complete(3, patch_case=True)
    labels = _labels(out)
    assert len(labels) == MAX_OPTIONS
    assert labels[:3] == [o["label"] for o in _OWN[:3]]
    assert _CLEANUP_LABEL in labels
    assert _COMPLETE_LABEL not in labels
    assert scenario_mod.VERSION_CHECK_OPTION["label"] in labels
    assert "Not shown for room" not in str(out["context"])
    assert normalize_ask(out) is not None


def test_patch_card_with_six_agent_options_adds_no_stock_option_and_names_no_cap() -> None:
    out = _complete(MAX_OPTIONS, patch_case=True)
    assert _labels(out) == [o["label"] for o in _OWN[:MAX_OPTIONS]]
    assert "Not shown for room" not in str(out["context"])


def test_threat_card_short_of_room_keeps_the_cleanup_exit_and_cuts_the_completion() -> None:
    out = _complete(4, patch_case=False)
    labels = _labels(out)
    assert len(labels) == MAX_OPTIONS
    assert _CLEANUP_LABEL in labels
    assert _COMPLETE_LABEL not in labels
    assert "Not shown for room" not in str(out["context"])


def test_threat_card_with_three_agent_options_keeps_every_stock_option_in_order() -> None:
    out = _complete(3, patch_case=False)
    stock = [o["label"] for o in scenario_mod.NOT_PLAYABLE_OPTIONS]
    # #5322: the run as it is joins the stock set; short of room the completion goes first (#4587), the run
    # and the reject and clean-up exit stay.
    assert _labels(out)[3:] == [scenario_mod.RUN_AS_IS_LABEL, stock[1], stock[2]]
    assert "Not shown for room" not in str(out["context"])


def test_threat_card_with_six_agent_options_adds_no_stock_option_and_names_no_cap() -> None:
    out = _complete(MAX_OPTIONS, patch_case=False)
    assert _labels(out) == [o["label"] for o in _OWN[:MAX_OPTIONS]]
    assert "Not shown for room" not in str(out["context"])


def test_fit_stock_keeps_the_display_order_of_what_it_keeps() -> None:
    wanted = [scenario_mod.VERSION_CHECK_OPTION, *scenario_mod.NOT_PLAYABLE_OPTIONS]
    kept = scenario_mod._fit_stock(wanted, 3)
    assert [o["key"] for o in kept] == ["V", "B", "C"]
    assert scenario_mod._fit_stock(wanted, 0) == []
    assert scenario_mod._fit_stock(wanted, -2) == []
