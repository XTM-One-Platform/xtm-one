# SPDX-License-Identifier: Apache-2.0

"""#7570 on PostgreSQL: the answer of a card write names the agent's sentences a platform line left off the card.

The same card is written on create and on update, through the work item service.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX
from app.services import work_item
from app.services.company_managed_writes import agent_writer
from app.services.ctem.core.card_leads import DRAFTED_CHANGE_LEAD, UNANSWERED_LINE
from tests import test_ctem_accept_covers_7282_postgres as covers

pytestmark = pytest.mark.integration

world = covers.world
_platform = covers._platform

SUBJECT = "The server srv-a runs the old release."
HOLD = "The security team asked that nothing changes on srv-a until its check is finished."
FILLER = [
    f"Fact {n}: the server is isolated, its owner knows about it, and no user signs in to it this week."
    for n in range(1, 7)
]
LONG = "\n".join([SUBJECT, *FILLER, HOLD])
LEFT_OFF = "left these sentences of your context off the card"


def _said(item: dict[str, Any]) -> list[str]:
    return [warning for warning in item.get("warnings") or [] if LEFT_OFF in warning]


async def test_create_and_update_name_the_same_sentences(world: Any) -> None:
    assert len(LONG) <= 800
    case_id = await covers._case(world, *covers.FOUR)
    created = await covers._file(world, case_id, covers._ask(context=LONG))
    card = created["ask"]
    assert card["context"].startswith(SUBJECT) and card["context"].endswith(UNANSWERED_LINE)
    assert HOLD not in card["context"] and HOLD in card["context_full"]
    (warning,) = _said(created)
    assert HOLD[:60] in warning

    shorter = await covers._rewrite(world, created["id"], ask=covers._ask(context=f"{SUBJECT}\n{HOLD}"))
    assert HOLD in shorter["ask"]["context"] and _said(shorter) == []

    updated = await covers._rewrite(world, created["id"], ask=covers._ask(context=LONG))
    assert updated["ask"]["context"] == card["context"] and _said(updated) == [warning]


async def test_a_new_execution_fault_names_what_its_drafted_change_left_off(world: Any) -> None:
    """The first platform line of this card is added before the case lines: the agent's text is read before both."""
    case_id = await covers._case(world, "srv-a")
    item = await work_item.create_work_item(
        user_id=str(world.person),
        title="The scheduled task did not run",
        description="brief",
        owner_agent_id=str(world.agent),
        correlation_key=f"{EXECUTION_FAILURE_PREFIX}injector-implant:{case_id}",
        needs_human=True,
        payload={
            "case_id": str(case_id),
            "injector_name": "OpenAEV Implant",
            "fault_kind": "payload",
            "payload_change": {
                "payload_id": "payload-1",
                "payload_name": "Scheduled task persistence",
                "change": "Run the scheduled task with the system account instead of the current user.",
                "rollback": "Run the task as the current user again.",
            },
        },
        ask={
            "question": "The scheduled task did not run on srv-a: what next?",
            "context": LONG,
            "options": [
                {"key": "repair_payload", "label": "Apply the fix", "effect": "The desk applies the change."},
                {"key": "fixed", "label": "Already fixed", "effect": "The steps run again."},
            ],
            "recommendation": "repair_payload",
        },
        writer=agent_writer(is_company_managed=False, agent_id=world.agent),
    )
    assert DRAFTED_CHANGE_LEAD in item["ask"]["context"] and HOLD not in item["ask"]["context"]
    (warning,) = _said(item)
    assert HOLD[:60] in warning
