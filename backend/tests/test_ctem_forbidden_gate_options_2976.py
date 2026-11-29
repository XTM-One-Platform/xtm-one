# SPDX-License-Identifier: Apache-2.0

"""The gate options an organization forbids are enforced on CTEM gate cards (#2976)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.services import ctem_decision_groups as groups
from app.services import ctem_gate_options as gate_options
from app.services import ctem_validation_scenario as scenario
from app.services import organization_context as org_context
from app.services import work_item

_DO_NOT_RUN = {
    "key": "do_not_run",
    "label": "Do not run",
    "effect": "Delete the scenario, set its arsenal actions UNVERIFIED, mobilize without validation.",
}
_RUN = {"key": "run", "label": "Launch the scenario", "effect": "The scenario runs against web-01."}
_VALIDATION = {
    "question": "Launch the validation scenario on web-01?",
    "context": "The scenario is complete and playable.",
    "options": [_RUN, _DO_NOT_RUN],
    "recommendation": "run",
}


def _forbid(monkeypatch: pytest.MonkeyPatch, entries: list[str]) -> None:
    async def _read(_db: Any) -> list[str]:
        return list(entries)

    monkeypatch.setattr(gate_options, "forbidden_gate_options", _read)


class _Db:
    async def get(self, _model: Any, _id: Any) -> Any:
        return None


def test_the_policy_holds_the_setting_off_by_default() -> None:
    assert org_context.PrioritizationPolicy().forbidden_gate_options == []
    policy = org_context.PrioritizationPolicy(forbidden_gate_options=["do_not_run", "cleanup"])
    assert gate_options.policy_forbidden(SimpleNamespace(prioritization_policy=policy)) == ["do_not_run", "cleanup"]
    with pytest.raises(ValidationError):
        org_context.PrioritizationPolicy(forbidden_gate_options=[""])
    assert gate_options.policy_forbidden(SimpleNamespace()) == []


def test_an_option_matches_by_key_or_by_intent() -> None:
    assert gate_options.forbidden_match(_DO_NOT_RUN, ["do_not_run"]) == "do_not_run"
    assert gate_options.forbidden_match(_DO_NOT_RUN, ["Do-Not-Run"]) == "Do-Not-Run"
    assert gate_options.forbidden_match(_DO_NOT_RUN, ["cleanup"]) == "cleanup"
    assert gate_options.forbidden_match(_RUN, ["do_not_run", "cleanup"]) is None
    assert gate_options.forbidden_match(_DO_NOT_RUN, []) is None


async def test_a_forbidden_agent_option_is_refused_naming_the_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid(monkeypatch, ["do_not_run"])
    with pytest.raises(ValueError, match=r"prioritization_policy\.forbidden_gate_options.*do_not_run"):
        await work_item._complete_case_ask(_Db(), f"ctem:validation:{uuid.uuid4()}", _VALIDATION)


async def test_a_non_ctem_item_is_never_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid(monkeypatch, ["do_not_run"])
    assert await work_item._complete_case_ask(_Db(), "dev:other", _VALIDATION) == _VALIDATION


async def test_without_the_setting_a_cleanup_option_asks_for_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid(monkeypatch, [])
    out = await work_item._complete_case_ask(_Db(), f"ctem:validation:{uuid.uuid4()}", _VALIDATION)
    by_key = {o["key"]: o for o in out["options"]}
    assert by_key["do_not_run"]["confirm"] is True
    assert "confirm" not in by_key["run"]
    assert out["recommendation"] == "run"


def test_a_not_playable_card_drops_the_stock_cleanup_when_forbidden() -> None:
    found = {"techniques_total": 4, "techniques_playable": 1, "playable": False, "name": "S", "url": None}
    # No agent cleanup option: since #2970 an agent option carrying the cleanup intent replaces the stock one.
    ask = scenario.complete_ask({**_VALIDATION, "options": [_RUN]}, found, None, "APT")
    labels = [o["label"] for o in ask["options"]]
    assert "Reject and clean up" in labels
    kept = gate_options.confirm_cleanups(gate_options.drop_forbidden(ask, ["cleanup"]))
    assert "Reject and clean up" not in [o["label"] for o in kept["options"]]
    assert kept["recommendation"] in {o["key"] for o in kept["options"]}
    confirmed = gate_options.confirm_cleanups(ask)
    stock = next(o for o in confirmed["options"] if o["label"] == "Reject and clean up")
    assert stock["confirm"] is True


def test_drop_moves_a_recommendation_left_without_its_option() -> None:
    ask = {**_VALIDATION, "recommendation": "do_not_run"}
    out = gate_options.drop_forbidden(ask, ["do_not_run"])
    assert [o["key"] for o in out["options"]] == ["run"] and out["recommendation"] == "run"
    assert gate_options.drop_forbidden(ask, []) is ask


def test_a_grouped_card_offers_no_decline_all_when_every_decline_key_is_forbidden() -> None:
    members = [{"item_id": str(uuid.uuid4()), "title": "web-01", "severity": "P2"}]
    keys = ["do_not_run", "run"]
    offered = [o["key"] for o in groups.build_ask(groups.FIRST_MEASURE, members, option_keys=keys)["options"]]
    assert groups.DECLINE_ALL in offered
    blocked = groups.build_ask(groups.FIRST_MEASURE, members, option_keys=keys, forbidden=["do_not_run"])
    assert groups.DECLINE_ALL not in [o["key"] for o in blocked["options"]]
    assert groups.decline_key(["decline", "do_not_run"], ["decline"]) == "do_not_run"
    assert groups.decline_key(None, ["decline"]) is None


def test_a_member_is_never_declined_into_a_forbidden_option() -> None:
    ask = {"options": [_RUN, _DO_NOT_RUN], "recommendation": "run"}
    assert groups.member_answer(ask, approving=False, legacy=False) == ("do_not_run", "Do not run")
    assert groups.member_answer(ask, approving=False, legacy=False, forbidden=["do_not_run"]) is None
    assert groups.member_answer(ask, approving=True, legacy=False, forbidden=["do_not_run"]) == (
        "run",
        "Launch the scenario",
    )
