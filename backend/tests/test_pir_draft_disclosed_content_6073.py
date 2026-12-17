"""A draft validation applies only what its approval card disclosed (#6073).

* The fingerprint of a draft's content (counts by type, container ids, rules)
  changes when a container is added, and is read back from a card's text.
* ``apply_opencti_draft`` with a ``draft_card_fn`` refuses a draft whose content
  no longer matches the fingerprint the card named, and validates an unchanged one.
* The answer stamp keeps the card context the person saw.
* The PIR desk prompts carry the fingerprint at card time and the re-file, the
  case record and the follow-up at gate answered time.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers.opencti import build_tools
from app.integrations.providers.opencti.draft_fingerprint import (
    FINGERPRINT_LABEL,
    disclosed,
    mismatch,
    summarize,
)
from app.services.pir_draft_card import answered_card_text, card_text
from app.tools.base import CallableToolExecutor, ToolCall

GROUPING_A = {"id": "g-a", "entity_type": "Grouping", "representative": {"main": "Hunt package A"}}
GROUPING_B = {"id": "g-b", "entity_type": "Grouping", "representative": {"main": "Hunt package B"}}
RULE = {"id": "i-1", "entity_type": "Indicator"}


# ---------------------------------------------------------------------------
# The fingerprint comparison (pure)
# ---------------------------------------------------------------------------


def test_fingerprint_names_containers_rules_and_counts() -> None:
    content = summarize([GROUPING_A, RULE], [{"id": "r-1"}])
    assert content.by_type == {"Grouping": 1, "Indicator": 1}
    assert content.containers == (("g-a", "Grouping", "Hunt package A"),)
    assert content.rules == 1 and content.relationships == 1 and content.objects == 3
    text = "\n".join(content.lines())
    assert "Hunt package A" in text and "g-a" in text
    assert disclosed(text) == content.digest


def test_an_added_container_changes_the_fingerprint() -> None:
    before = summarize([GROUPING_A, RULE])
    after = summarize([GROUPING_A, RULE, GROUPING_B, RULE | {"id": "i-2"}])
    assert before.digest != after.digest
    why = mismatch(before.digest, after)
    assert why is not None and before.digest in why and after.digest in why


def test_the_same_content_in_another_order_matches() -> None:
    one = summarize([GROUPING_A, RULE, GROUPING_B])
    two = summarize([GROUPING_B, GROUPING_A, RULE])
    assert mismatch(one.digest, two) is None


def test_a_card_naming_no_fingerprint_covers_nothing() -> None:
    assert disclosed("Validate this draft? It holds 1 Grouping.") is None
    assert mismatch(None, summarize([GROUPING_A])) is not None


def test_the_answered_card_context_is_read_first() -> None:
    answered = SimpleNamespace(payload={"answer": {"context": f"{FINGERPRINT_LABEL} abcdef0123456789"}}, ask=None)
    waiting = SimpleNamespace(payload={}, ask={"context": f"{FINGERPRINT_LABEL} 0123456789abcdef"})
    assert disclosed(card_text(answered)) == "abcdef0123456789"
    assert disclosed(card_text(waiting)) == "0123456789abcdef"


def test_only_a_card_a_person_answered_is_checked() -> None:
    """Review of #6082: a waiting card applied by a gate that runs alone is never compared."""
    answered = SimpleNamespace(
        payload={"answer": {"answered_by": "p@x", "context": f"{FINGERPRINT_LABEL} abcdef0123456789"}}, ask=None
    )
    waiting = SimpleNamespace(payload={}, ask={"context": "Validate this draft? (filed before #6073)"})
    legacy_answer = SimpleNamespace(payload={"answer": {"answered_by": "p@x"}}, ask={"context": "old card"})
    assert disclosed(answered_card_text(answered) or "") == "abcdef0123456789"
    assert answered_card_text(waiting) is None, "no person answered it: the gate applies it alone"
    assert answered_card_text(legacy_answer) == "old card", "an answered card naming no fingerprint still fails closed"


# ---------------------------------------------------------------------------
# apply_opencti_draft enforces it
# ---------------------------------------------------------------------------


def _graph(entities: list[dict[str, Any]]) -> tuple[Any, list[str]]:
    validated: list[str] = []

    def answer(headers: Any, query: str, variables: dict[str, Any]) -> tuple[dict[str, Any], int]:
        if "draftWorkspaceValidate" in query:
            validated.append(str(variables.get("id")))
            return {"data": {"draftWorkspaceValidate": {"id": "work-1"}}}, 200
        if "draftWorkspaceEntities" in query:
            edges = [{"node": n} for n in entities]
            return {"data": {"draftWorkspaceEntities": {"pageInfo": {"hasNextPage": False}, "edges": edges}}}, 200
        if "draftWorkspaceRelationships" in query:
            return {"data": {"draftWorkspaceRelationships": {"pageInfo": {"hasNextPage": False}, "edges": []}}}, 200
        if "draftWorkspace" in query:
            status = "validated" if validated else "open"
            return {"data": {"draftWorkspace": {"id": "d-1", "name": "Hunt", "draft_status": status}}}, 200
        return {"data": {}}, 200

    return answer, validated


async def _apply(card: str | None, entities: list[dict[str, Any]]) -> tuple[str, list[str]]:
    executor = CallableToolExecutor()

    async def _card(_draft_id: str) -> str | None:
        return card

    build_tools(
        "https://octi.test||static-token",
        executor,
        autonomous=True,
        gated_draft_validation=True,
        draft_card_fn=_card,
    )
    answer, validated = _graph(entities)

    async def _fake(self: Any, method: str, url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        payload, status = answer(kwargs.get("headers") or {}, body.get("query", ""), body.get("variables") or {})
        return httpx.Response(status, json=payload, request=httpx.Request(method, url))

    with patch.object(httpx.AsyncClient, "request", _fake):
        result = await executor.execute_tool(
            ToolCall(id="a", name="apply_opencti_draft", arguments={"draft_id": "d-1"})
        )
    return str(result.content), validated


@pytest.mark.asyncio
async def test_a_draft_changed_since_its_card_is_not_applied() -> None:
    shown = "\n".join(summarize([GROUPING_A, RULE]).lines())
    result, validated = await _apply(shown, [GROUPING_A, RULE, GROUPING_B])
    assert validated == [], "nothing may reach the live graph"
    assert result.startswith("Error:") and "Nothing was changed" in result
    assert "Hunt package A" in result and "Hunt package B" in result, "the re-filed card names every container"


@pytest.mark.asyncio
async def test_an_unchanged_draft_is_applied() -> None:
    shown = "\n".join(summarize([GROUPING_A, RULE]).lines())
    result, validated = await _apply(shown, [GROUPING_A, RULE])
    assert validated == ["d-1"]
    assert result.startswith("✅ Draft"), result


@pytest.mark.asyncio
async def test_a_card_with_no_fingerprint_applies_nothing() -> None:
    result, validated = await _apply("Validate this draft? One Grouping.", [GROUPING_A])
    assert validated == [] and result.startswith("Error:")


@pytest.mark.asyncio
async def test_a_draft_no_card_gates_is_applied_as_before() -> None:
    result, validated = await _apply(None, [GROUPING_A, GROUPING_B])
    assert validated == ["d-1"], result


# ---------------------------------------------------------------------------
# The PIR desk prompts
# ---------------------------------------------------------------------------


def test_the_desk_prompts_carry_the_disclosure_rule() -> None:
    from app.agents import opencti_pir_desk as desk

    assert "draft fingerprint" in desk._DRAFT_APPROVAL and "with_content true" in desk._DRAFT_APPROVAL
    answered = next(a for a in desk.PIR_DESK_ASSIGNMENTS if "draft validation" in str(a.get("description")))
    prompt = answered["prompt"]
    assert "applies only the content the card disclosed" in prompt
    assert "approved by the person who" in prompt
    assert desk.FOLLOWUP_PREFIX in prompt
