"""A dismissed good-practice suggestion lapses only when the field it is about changes (#2920).

Pinned here, without a database:

1. Each good-practice kind is stored on the facet of the field it is about (handovers, chat,
   automations, knowledge); ``other`` and ``member_without_role`` on ``setup`` (everything but
   the card). A persona or description wording edit lapses none of them.
2. A change of that field still lapses the dismissal and says which part changed.
3. A holding record stored on ``config`` before #2920 (card included) is settled on its facet
   (``settled_dismissals``, ``settle_dismissals``), so a later wording edit no longer lapses it;
   a description record on ``card`` is left as is.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.services import fleet_docs
from app.services.fleet_doc_findings import (clean_findings, dismissal_print,
                                             dismissal_record, facet_of,
                                             lapse_reason, settled_dismissals,
                                             unsettled)
from app.services.fleet_practice_suggestions import PRACTICE_KINDS


def _agent(**over) -> SimpleNamespace:
    base = {
        "id": uuid.UUID(int=1),
        "name": "Analyst",
        "slug": "analyst",
        "description": "Triages the queue.",
        "persona": "You triage.",
        "builtin_tool_ids": ["web"],
        "integration_bindings": [],
        "mcp_server_ids": [],
        "skill_ids": [],
        "handover_agent_ids": [],
        "handover_types": {},
        "human_in_the_loop": False,
        "approve_tool_calls": None,
        "disable_chat": False,
        "knowledge_base_ids": [],
        "knowledge_base_permissions": {},
    }
    return SimpleNamespace(**{**base, **over})


def _row(**over) -> SimpleNamespace:
    base = {
        "id": uuid.UUID(int=7),
        "agent_id": uuid.UUID(int=1),
        "role": "member",
        "role_label": "Analyst",
        "parent_member_id": None,
        "is_exposed": False,
        "context_inclusion": None,
        "collaboration_instruction": None,
        "organization_scope": None,
    }
    return SimpleNamespace(**{**base, **over})


def _fleet_row() -> SimpleNamespace:
    return SimpleNamespace(
        name="Office",
        description="",
        skills=[],
        default_context_inclusion="none",
        default_collaboration_instruction="",
        orchestrator_agent_id=None,
    )


def _automation(name: str = "Inbox") -> SimpleNamespace:
    return SimpleNamespace(
        agent_id=uuid.UUID(int=1), name=name, trigger_type="work_item", trigger_config={}, enabled=True
    )


def _prints(agent=None, row=None, assignments=None) -> dict[str, str]:
    agent = agent or _agent()
    return fleet_docs.member_fingerprints(_fleet_row(), [row or _row()], {agent.id: agent}, assignments or [])


def _finding(kind: str) -> dict:
    [clean] = clean_findings([{"kind": kind, "member": "Analyst", "subject": kind, "finding": f"Analyst: {kind}."}])
    # The practice kinds are not model kinds: keep the kind as computed.
    return {**clean, "kind": kind}


def _dismissed(kind: str, prints: dict[str, str]) -> dict:
    finding = _finding(kind)
    facet, member_print = dismissal_print(finding, prints)
    [record] = dismissal_record({}, finding, member_print, by="u", facet=facet)
    return record


WORDING_EDITS = [
    {"persona": "You triage the queue, carefully and fast."},
    {"description": "Triages the whole queue."},
]
FIELD_EDITS = {
    "member_cannot_consult_orchestrator": ({"handover_agent_ids": [str(uuid.UUID(int=2))]}, "handovers"),
    "member_chat_open": ({"disable_chat": True}, "chat"),
    "fleet_without_working_knowledge": ({"knowledge_base_ids": ["kb-1"]}, "knowledge bases"),
    "orchestrator_cannot_write_knowledge": ({"knowledge_base_permissions": {"kb-1": "write"}}, "knowledge bases"),
    "member_missing_working_knowledge": ({"knowledge_base_ids": ["kb-1"]}, "knowledge bases"),
    "several_writers_on_working_knowledge": ({"knowledge_base_ids": ["kb-1"]}, "knowledge bases"),
}


# ── 1. a wording edit lapses no setup dismissal ────────────────────────────


@pytest.mark.parametrize("kind", [*PRACTICE_KINDS, "other", "member_without_role"])
@pytest.mark.parametrize("edit", WORDING_EDITS)
def test_a_wording_edit_lapses_no_setup_dismissal(kind, edit) -> None:
    before = _prints()
    record = _dismissed(kind, before)
    assert record["print_facet"] == facet_of(kind) != "config", kind
    assert lapse_reason(record, _prints(agent=_agent(**edit))) is None, (kind, edit)


def test_every_practice_kind_has_its_own_facet() -> None:
    assert {facet_of(k) for k in PRACTICE_KINDS} == {"handovers", "chat", "automations", "knowledge"}


# ── 2. a change of the field still lapses it ───────────────────────────────


@pytest.mark.parametrize("kind", sorted(FIELD_EDITS))
def test_a_change_of_its_field_lapses_the_dismissal(kind) -> None:
    edit, part = FIELD_EDITS[kind]
    before = _prints()
    record = _dismissed(kind, before)
    assert lapse_reason(record, _prints(agent=_agent(**edit))) == f"Analyst was reconfigured since ({part})"


@pytest.mark.parametrize("kind", ["owner_without_inbox", "orchestrator_without_listeners"])
def test_an_automation_change_lapses_an_automation_dismissal(kind) -> None:
    before = _prints()
    record = _dismissed(kind, before)
    assert lapse_reason(record, _prints(agent=_agent(disable_chat=True))) is None
    after = _prints(assignments=[_automation()])
    assert lapse_reason(record, after) == "Analyst was reconfigured since (automations)"


def test_a_chat_dismissal_survives_a_handover_change() -> None:
    before = _prints()
    record = _dismissed("member_chat_open", before)
    assert lapse_reason(record, _prints(agent=_agent(handover_agent_ids=["x"]))) is None


def test_an_other_dismissal_lapses_on_a_tool_change() -> None:
    before = _prints()
    record = _dismissed("other", before)
    assert lapse_reason(record, _prints(agent=_agent(builtin_tool_ids=["web", "files"]))) == (
        "Analyst was reconfigured since"
    )


# ── 3. a record stored on config is settled on its facet ───────────────────


def _on_config(kind: str, prints: dict[str, str]) -> dict:
    """A record as written before #2920: the config print, card included."""
    finding = _finding(kind)
    [record] = dismissal_record({}, finding, prints["analyst#config"], by="u", facet="config")
    return record


def test_a_config_record_lapses_on_a_wording_edit_before_it_is_settled() -> None:
    before = _prints()
    record = _on_config("member_chat_open", before)
    assert unsettled(record)
    assert lapse_reason(record, _prints(agent=_agent(persona="Reworded."))) is not None


@pytest.mark.parametrize("kind", ["member_chat_open", "member_cannot_consult_orchestrator", "other"])
def test_a_settled_config_record_survives_a_wording_edit(kind) -> None:
    before = _prints()
    [settled], changed = settled_dismissals([_on_config(kind, before)], before)
    assert changed and settled["print_facet"] == facet_of(kind)
    assert not unsettled(settled)
    assert lapse_reason(settled, _prints(agent=_agent(persona="Reworded."))) is None


def test_a_card_record_is_not_moved() -> None:
    before = _prints()
    record = _dismissed("description_mismatch", before)
    assert record["print_facet"] == "card" and not unsettled(record)
    out, changed = settled_dismissals([record], before)
    assert not changed and out == [record]


def test_a_lapsed_config_record_is_left_as_is() -> None:
    before = _prints()
    record = _on_config("member_chat_open", before)
    after = _prints(agent=_agent(persona="Reworded."))
    out, changed = settled_dismissals([record], after)
    assert not changed and out == [record]


@pytest.mark.asyncio
async def test_settle_dismissals_moves_a_config_record_once(monkeypatch) -> None:
    prints = _prints()

    async def _member_prints(_db, _fleet):
        return dict(prints)

    monkeypatch.setattr(fleet_docs, "current_member_fingerprints", _member_prints)
    fleet = SimpleNamespace(
        documentation={"sections": {"purpose": "x"}, "dismissed_findings": [_on_config("member_chat_open", prints)]}
    )
    assert await fleet_docs.settle_dismissals(None, fleet) is True
    [record] = fleet.documentation["dismissed_findings"]
    assert record["print_facet"] == "chat"
    assert await fleet_docs.settle_dismissals(None, fleet) is False
