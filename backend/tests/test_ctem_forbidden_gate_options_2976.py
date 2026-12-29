# SPDX-License-Identifier: Apache-2.0

"""Every option an agent writes on a CTEM gate card is accepted; a cleanup asks for a second click.

The ``forbidden_gate_options`` setting of #2976 was withdrawn (29 Nov 2026):
reject and clean up, skip the validation, a ticket instead and do not run are
the agent's call, guided by its instructions, never refused by the platform.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.services import work_item
from app.services.ctem.cases import decision_group_cards
from app.services.ctem.decisions import decision_groups as groups
from app.services.ctem.validation import gate_options
from app.services.ctem.validation import validation_scenario as scenario
from app.services.organization import profile as org_context

_DO_NOT_RUN = {
    "key": "do_not_run",
    "label": "Do not run",
    "effect": "Delete the scenario, set its arsenal actions UNVERIFIED, mobilize without validation.",
}
_TICKET = {"key": "ticket_instead", "label": "Ticket instead", "effect": "A ticket is filed; nothing runs."}
_REJECT = {"key": "reject", "label": "Reject and clean up", "effect": "The scenario is deleted."}
_RUN = {"key": "run", "label": "Launch the scenario", "effect": "The scenario runs against web-01."}
_VALIDATION = {
    "question": "Launch the validation scenario on web-01?",
    "context": "The scenario is complete and playable.",
    "options": [_RUN, _DO_NOT_RUN, _TICKET, _REJECT],
    "recommendation": "run",
}


class _Db:
    async def get(self, _model: Any, _id: Any) -> Any:
        return None


def test_the_withdrawn_setting_is_gone_and_a_stored_value_still_loads() -> None:
    assert "forbidden_gate_options" not in org_context.PrioritizationPolicy.model_fields
    policy = org_context.PrioritizationPolicy.model_validate({"forbidden_gate_options": ["do_not_run", "cleanup"]})
    assert "forbidden_gate_options" not in policy.model_dump()
    for name in ("refuse_forbidden", "drop_forbidden", "forbidden_match", "policy_forbidden", "forbidden_gate_options"):
        assert not hasattr(gate_options, name)


async def test_every_agent_option_is_accepted_and_a_cleanup_asks_for_confirmation() -> None:
    out = await work_item._complete_case_ask(_Db(), f"ctem:validation:{uuid.uuid4()}", _VALIDATION)
    by_key = {o["key"]: o for o in out["options"]}
    assert set(by_key) == {"run", "do_not_run", "ticket_instead", "reject"}
    assert by_key["do_not_run"]["confirm"] is True
    assert by_key["reject"]["confirm"] is True
    assert "confirm" not in by_key["run"]
    assert out["recommendation"] == "run"


async def test_a_non_ctem_item_is_returned_as_given() -> None:
    assert await work_item._complete_case_ask(_Db(), "dev:other", _VALIDATION) == _VALIDATION


def test_a_not_playable_card_keeps_the_stock_cleanup_confirmed() -> None:
    found = {"techniques_total": 4, "techniques_playable": 1, "playable": False, "name": "S", "url": None}
    ask = scenario.complete_ask({**_VALIDATION, "options": [_RUN]}, found, None, "APT")
    confirmed = gate_options.confirm_cleanups(ask)
    stock = next(o for o in confirmed["options"] if o["label"] == "Reject and clean up")
    assert stock["confirm"] is True


def test_a_grouped_card_offers_decline_all_on_any_decline_key() -> None:
    members = [{"item_id": str(uuid.uuid4()), "title": "web-01", "severity": "P2"}]
    offered = decision_group_cards.build_ask(
        decision_group_cards.FIRST_MEASURE, members, option_keys=["do_not_run", "run"]
    )["options"]
    assert decision_group_cards.DECLINE_ALL in [o["key"] for o in offered]
    assert decision_group_cards.decline_key(None) == decision_group_cards.CASE_DECLINE
    ask = {"options": [_RUN, _DO_NOT_RUN], "recommendation": "run"}
    assert groups.member_answer(ask, approving=False, legacy=False) == ("do_not_run", "Do not run")
    assert groups.member_answer(ask, approving=True, legacy=False) == ("run", "Launch the scenario")
