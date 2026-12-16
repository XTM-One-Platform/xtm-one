"""The loop reminder goes through the gate's owner, never a write on a peer's item (#5605).

The CTEM loop orchestrator reads the gate decision items its fleet peers own
through the fleet member read tier (#2381), which never widens a write. The
"Loop reminder due" prompt told it to add a note on the gate's decision item:
on a peer-owned gate every such note was refused "not found or not accessible".

These tests pin the three acceptance cases of the issue:

* the seeded prompt routes a reminder on a peer-owned gate to the owning
  member (a deduped work item) and records it on the case's own item, and
  keeps the note on a gate the loop owns;
* ``get_work_item`` flags an item read through a read tier only as read-only
  for this agent (fleet peer), and not an item the agent may write;
* the refusal wording of a write stays uniform (#4947) and the fleet tier
  still never widens a write (#2381).

No database: SQL is compiled and read, sessions are queued fakes.
"""

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

import app.agents.builtin_agents as ba
import app.services.work_item as wi_service
from app.services.builtin_tools.work_items import _full_item_text
from app.services.company_managed_writes import agent_writer

AGENT = uuid.uuid4()
CM_AGENT = agent_writer(is_company_managed=True, agent_id=AGENT)


def _reminder_prompt() -> str:
    (reminder,) = [a for a in ba.CTEM_F1_ASSIGNMENTS if a["name"] == ba.CTEM_LOOP_REMINDER]
    return reminder["prompt"]


# -- 1. The seeded prompt ----------------------------------------------------


def test_a_peer_owned_gate_is_reminded_through_its_owner():
    prompt = _reminder_prompt()
    assert "never write on it" in prompt
    assert "owner_agent_id" in prompt and "= the item's owner agent" in prompt
    assert "`ctem:f1:reminder:CASE_ID:DECISION_ITEM_ID`" in prompt
    assert "dedupe true" in prompt
    # The reminder is recorded on the case's own item.
    assert "note on the case's own work item keyed `ctem:f1:case:`" in prompt
    # The flag the loop reads is the one get_work_item writes.
    assert "read-only for this agent (fleet peer)" in prompt


def test_a_gate_the_loop_owns_keeps_its_note_and_the_sla_rearm():
    prompt = _reminder_prompt()
    assert "when you own it (no read-only line), add one note on it naming the decision" in prompt
    # #5620: the SLA no longer stops the re-arm; the next reminder is always armed.
    assert "Then arm the next reminder, always as" in prompt
    assert "only if the case's SLA has not passed" not in prompt
    assert "Never remind twice for the same gate in one run." in prompt


def test_fleets_already_seeded_take_the_new_prompt():
    # The prompt is part of the seeded definition the boot rewrites (seed is the source of truth).
    assert any(a["name"] == ba.CTEM_LOOP_REMINDER and "#5605" in a["prompt"] for a in ba.BUILTIN_ASSIGNMENTS)


# -- 2. get_work_item flags a peer's item --------------------------------------


class _Result:
    def __init__(self, one=None):
        self._one = one

    def scalar_one_or_none(self):
        return self._one


class _Session:
    def __init__(self, results):
        self._results = list(results)
        self.statements: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement):
        self.statements.append(statement)
        return self._results.pop(0) if self._results else _Result()


def _sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect())).lower()


@pytest.mark.asyncio
async def test_an_item_outside_every_write_tier_reads_as_a_peer_item():
    session = _Session([_Result(one=None)])
    item = SimpleNamespace(id=uuid.uuid4())
    assert await wi_service._read_through_fleet_tier_only(session, item, None, [], CM_AGENT) is True
    # The check is the write gate itself: the fleet member read tier is not in it.
    assert "work_items.id =" in _sql(session.statements[0])


@pytest.mark.asyncio
async def test_an_item_the_agent_may_write_is_not_flagged():
    item = SimpleNamespace(id=uuid.uuid4())
    session = _Session([_Result(one=item.id)])
    assert await wi_service._read_through_fleet_tier_only(session, item, None, [], CM_AGENT) is False


@pytest.mark.asyncio
async def test_a_person_or_a_writer_without_an_agent_is_never_flagged():
    item = SimpleNamespace(id=uuid.uuid4())
    for reader in (agent_writer(is_company_managed=True), agent_writer(is_company_managed=False)):
        session = _Session([])
        assert await wi_service._read_through_fleet_tier_only(session, item, None, [], reader) is False
        assert session.statements == []


def _item(**extra):
    return {
        "id": str(uuid.uuid4()),
        "title": "Gate",
        "status": "open",
        "priority": "high",
        "description": "",
        **extra,
    }


def test_the_tool_text_names_a_peer_item_read_only():
    text = _full_item_text(_item(peer_read_only=True), [], 0, False)
    assert "read-only for this agent (fleet peer)" in text


def test_the_tool_text_of_an_own_item_has_no_flag():
    text = _full_item_text(_item(peer_read_only=False), [], 0, False)
    assert "fleet peer" not in text


# -- 3. Refusal wording and the write gate are unchanged -----------------------


def test_the_fleet_tier_still_never_widens_a_write(monkeypatch):
    from sqlalchemy import literal_column

    monkeypatch.setattr(
        wi_service, "_fleet_member_read_clause", lambda _a: literal_column("5605") == literal_column("5605")
    )
    marker = "5605 = 5605"
    read_sql = _sql(select(wi_service.WorkItem.id).where(wi_service._visible_clause(None, [], CM_AGENT)))
    write_sql = _sql(select(wi_service.WorkItem.id).where(wi_service._writable_clause(None, [], CM_AGENT)))
    assert marker in read_sql
    assert marker not in write_sql


@pytest.mark.asyncio
async def test_a_refused_write_keeps_the_uniform_wording(monkeypatch):
    from app.services.builtin_tools import build_work_item_tools
    from app.tools.base import ToolCall

    async def _none(*_a, **_k):
        return None

    monkeypatch.setattr(wi_service, "update_work_item", _none)
    _defs, executor = build_work_item_tools(
        SimpleNamespace(), str(uuid.uuid4()), str(AGENT), company_managed_agent=True
    )
    item_id = str(uuid.uuid4())
    result = await executor.execute_tool(
        ToolCall(id=str(uuid.uuid4()), name="update_work_item", arguments={"work_item_id": item_id, "note": "x"})
    )
    assert f"Work item `{item_id}` not found or not accessible." in result.content
