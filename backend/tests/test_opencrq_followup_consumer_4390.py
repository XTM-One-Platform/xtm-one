"""A decision a seeded desk files for a person has a consumer of its answer (#4390).

The risk budget desk filed its register-write follow-ups with ``needs_human``
under a key its "Gate answered" listener did not take: the person's "written"
answer reopened the item and nothing read the value back. The seed now lists
the follow-up prefix, every seeded fleet is checked the same way, and an agent
filing such an item with no consumer is warned in the tool result.
"""

from __future__ import annotations

import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents import opencrq_risk_budget_desk as crq
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS
from app.agents.gate_answered import GATE_ANSWERED
from app.services import work_item_answer_consumers as consumers


def _gate(slug: str) -> dict:
    found = [a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == slug and a["name"] == GATE_ANSWERED]
    assert len(found) == 1, slug
    return found[0]


def _item(key: str, owner: uuid.UUID, *, status: str = "open") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner_agent_id=owner,
        created_by_agent_id=owner,
        claimed_by_agent_id=None,
        claimed_by_run_id=None,
        correlation_key=key,
        title="Set the risk tolerance in OpenCRQ",
        status=status,
        priority="medium",
        user_id=uuid.uuid4(),
        is_company_managed=False,
        workspace_id=None,
        blocked_on=None,
        blocked_on_refs=None,
        blocked_reason=None,
        needs_human=True,
        result=None,
    )


def _db(assignments: list) -> MagicMock:
    db = MagicMock()
    db.get = AsyncMock(return_value=SimpleNamespace(enabled=True))
    result = MagicMock()
    result.scalars.return_value.all.return_value = assignments
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.fixture
def no_inbox(monkeypatch):
    monkeypatch.setattr(consumers, "_an_inbox_takes", AsyncMock(return_value=False))


def _seeded_gate_row(slug: str) -> SimpleNamespace:
    return SimpleNamespace(trigger_type="platform_event", trigger_config=_gate(slug)["trigger_config"])


# ── the seed: the follow-up key is the listener's ──────────────────────────


@pytest.mark.asyncio
async def test_an_answered_followup_has_a_consumer_with_the_seeded_gate(no_inbox):
    owner = uuid.uuid4()
    item = _item(f"{crq.FOLLOWUP_PREFIX}risk-tolerance:x", owner)
    assert await consumers.has_answer_consumer(_db([_seeded_gate_row(crq.ORCHESTRATOR)]), item)


@pytest.mark.asyncio
async def test_without_the_followup_prefix_the_answer_had_no_consumer(no_inbox):
    """The defect of #4390: the gate built on the two decision prefixes alone."""
    from app.agents.gate_answered import gate_answered_assignment

    old = gate_answered_assignment(
        {},
        prefixes=(crq.RECOMMENDATION_PREFIX, crq.APPROVAL_PREFIX),
        inherit_switch_from="Weekly investment review",
        description="d",
        apply="a",
    )
    row = SimpleNamespace(trigger_type="platform_event", trigger_config=old["trigger_config"])
    item = _item(f"{crq.FOLLOWUP_PREFIX}risk-tolerance:x", uuid.uuid4())
    assert not await consumers.has_answer_consumer(_db([row]), item)


def test_the_followup_is_filed_with_its_key_and_applied_by_a_read_back():
    prompt = _gate(crq.ORCHESTRATOR)["prompt"]
    assert crq.FOLLOWUP_PREFIX in crq.DECISION_PREFIXES
    assert crq.FOLLOWUP_PREFIX.startswith("opencrq:risk-budget-desk:")
    # The approval branch files it under the listened key, the follow-up branch reads it back.
    assert f"keyed {crq.FOLLOWUP_PREFIX}" in prompt
    assert f"A key starting {crq.FOLLOWUP_PREFIX}" in prompt
    assert "read the value back in OpenCRQ (read only)" in prompt
    assert "complete the follow-up with the value read back" in prompt
    assert "a later run completes" not in prompt


def test_the_persona_keys_the_followup():
    from pathlib import Path

    persona = Path(crq.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{crq.ORCHESTRATOR}.md"
    text = persona.read_text(encoding="utf-8")
    assert f"`{crq.FOLLOWUP_PREFIX}`" in text
    assert "on a later run" not in text


# ── every seeded fleet: a key filed with needs_human has a consumer ─────────

#: A work-item key prefix a seeded prompt names (``<product>:<desk>:<kind>:``).
_KEY = re.compile(r"\b((?:opencrq|opencti|openaev):[a-z0-9-]+:[a-z0-9-]+:)")


def _consumed_prefixes(slug: str) -> tuple[str, ...]:
    out: list[str] = []
    for a in BUILTIN_ASSIGNMENTS:
        if a["agent_slug"] != slug:
            continue
        config = a.get("trigger_config") or {}
        if a["trigger_type"] == "work_item" and config.get("correlation_prefix"):
            out.append(config["correlation_prefix"])
        if a["trigger_type"] == "platform_event":
            key = (config.get("filter") or {}).get("correlation_key") or {}
            out.extend(key.get("starts_with") or ())
    return tuple(out)


def _desk_orchestrators() -> list[str]:
    slugs = {a["agent_slug"] for a in BUILTIN_ASSIGNMENTS if a["name"] == GATE_ANSWERED}
    return sorted(s for s in slugs if not s.startswith("ctem-"))


@pytest.mark.parametrize("slug", _desk_orchestrators())
def test_every_needs_human_key_a_desk_files_has_a_consumer(slug: str):
    """Each sentence of the orchestrator's seeded prompts that files an item with
    needs_human names keys its Gate answered listener or one of its inboxes takes."""
    consumed = _consumed_prefixes(slug)
    assert consumed, slug
    sentences = [
        s
        for a in BUILTIN_ASSIGNMENTS
        if a["agent_slug"] == slug
        for s in re.split(r"(?<=[.;])\s", a["prompt"])
        if "needs_human" in s
    ]
    uncovered = {key for s in sentences for key in _KEY.findall(s) if not key.startswith(consumed)}
    assert uncovered == set(), (slug, uncovered)


# ── the filing warning ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_filing_check_reads_the_reopen_the_answer_makes(no_inbox):
    owner = uuid.uuid4()
    blocked = _item(f"{crq.FOLLOWUP_PREFIX}risk-tolerance:x", owner, status="blocked")
    db = _db([_seeded_gate_row(crq.ORCHESTRATOR)])
    # Still blocked at filing: read as the open the answer will set.
    assert not await consumers.has_answer_consumer(db, blocked)
    assert await consumers.has_answer_consumer(db, blocked, status="open")


def _session_of(item: SimpleNamespace) -> type:
    class _Session:
        async def __aenter__(self) -> SimpleNamespace:
            return SimpleNamespace(get=AsyncMock(return_value=item))

        async def __aexit__(self, *exc: object) -> bool:
            return False

    return _Session


@pytest.mark.asyncio
async def test_a_needs_human_item_whose_owner_cannot_run_answers_the_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    item = _item("opencrq:risk-budget-desk:other:x", uuid.uuid4(), status="blocked")
    monkeypatch.setattr(database, "async_session", _session_of(item))
    seen: dict = {}

    async def _none(db, it, **kwargs):
        seen.update(kwargs)
        return False

    monkeypatch.setattr(consumers, "has_answer_consumer", _none)
    monkeypatch.setattr(consumers, "owner_unavailable", AsyncMock(return_value=(consumers.OWNER_DISABLED, "Desk")))
    warning = await consumers.answer_consumer_warning(item.id)
    assert warning and "will not be applied" in warning and "Desk is disabled" in warning
    assert item.correlation_key in warning
    assert seen == {"previous_status": "blocked", "status": "open"}


@pytest.mark.asyncio
async def test_no_listener_and_no_inbox_is_no_warning_the_platform_applies_it_5996(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An enabled owner with no consumer files freely: the platform starts its run for the answer.
    from app.core import database

    item = _item("opencrq:risk-budget-desk:other:x", uuid.uuid4(), status="blocked")
    monkeypatch.setattr(database, "async_session", _session_of(item))
    monkeypatch.setattr(consumers, "has_answer_consumer", AsyncMock(return_value=False))
    monkeypatch.setattr(consumers, "owner_unavailable", AsyncMock(return_value=None))
    assert await consumers.answer_consumer_warning(item.id) is None


@pytest.mark.asyncio
async def test_no_warning_with_a_consumer_or_no_person_decision(monkeypatch):
    from app.core import database

    item = _item(f"{crq.FOLLOWUP_PREFIX}x", uuid.uuid4(), status="blocked")
    monkeypatch.setattr(database, "async_session", _session_of(item))
    monkeypatch.setattr(consumers, "has_answer_consumer", AsyncMock(return_value=True))
    assert await consumers.answer_consumer_warning(item.id) is None
    monkeypatch.setattr(consumers, "has_answer_consumer", AsyncMock(return_value=False))
    item.needs_human = None
    assert await consumers.answer_consumer_warning(item.id) is None
    assert await consumers.answer_consumer_warning("not-a-uuid") is None


@pytest.mark.asyncio
async def test_create_work_item_with_needs_human_returns_the_warning(monkeypatch):
    from app.services import work_item as wi_service
    from app.services import work_item_context as ctx
    from app.services.builtin_tools import build_work_item_tools
    from app.tools.base import ToolCall

    owner = str(uuid.uuid4())

    async def _fake_create(**kwargs):
        return {
            "id": str(uuid.uuid4()),
            "title": kwargs["title"],
            "status": "blocked",
            "priority": "medium",
            "owner_agent_id": kwargs.get("owner_agent_id"),
            "needs_human": True,
        }

    async def _pickup(item):
        return "waiting_for_person"

    monkeypatch.setattr(wi_service, "create_work_item", _fake_create)
    monkeypatch.setattr(ctx, "new_item_pickup_state", _pickup)
    monkeypatch.setattr(consumers, "answer_consumer_warning", AsyncMock(return_value="nothing applies it"))
    _, executor = build_work_item_tools(SimpleNamespace(), str(uuid.uuid4()), owner)
    arguments = {
        "title": "Set the risk tolerance",
        "owner_agent_id": owner,
        "needs_human": True,
        "ask": {
            "question": "Is it written?",
            "context": "The approved value.",
            "options": [
                {"key": "A", "label": "Written", "effect": "Read back"},
                {"key": "B", "label": "Not yet", "effect": "Wait"},
            ],
            "recommendation": "A",
        },
    }
    result = await executor.execute_tool(ToolCall(id="c1", name="create_work_item", arguments=arguments))
    assert "  - Warning: nothing applies it" in result.content, result.content
