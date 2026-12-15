"""A not-found on an id the run never saw is the agent's error, not the module's answer (#4559).

Reproduction: a CTEM loop run read OpenAEV injector contract ``C`` five times
in earlier tool results, then called ``get_openaev_injector_contract`` with
``C``'s first 8 characters and an invented rest. OpenAEV answered 404; the
agent told the decider the module "could not serve" the template and disposed
the tool_error friction ``knowledge -> accepted``.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from app.llm.base import ChatMessage
from app.services import frictions
from app.tools import agent_loop
from app.tools.base import ToolCall, ToolResult
from app.tools.id_provenance import (ID_NOT_SEEN_MARKER, unseen_id_hint,
                                     with_unseen_id_hint)
from tests.test_frictions import (AGENT, RUN, USER,  # noqa: F401 - fixtures
                                  published, store)

REAL = "3f1c9a2e-7b44-4c1d-9e2f-0a6b5c4d3e21"
FABRICATED = "3f1c9a2e-0000-4abc-8def-123456789abc"
NOT_FOUND = "Error: OpenAEV resource not found for get injector contract. Threat arsenal item not found"


def _run_messages() -> list[ChatMessage]:
    return [
        ChatMessage(role="system", content="You are the Loop Orchestrator."),
        ChatMessage(role="user", content="Prepare the validation gate of the case."),
        ChatMessage(
            role="tool", content=f'{{"items": [{{"contract_id": "{REAL}"}}]}}', tool_call_id="1", name="get_work_item"
        ),
        # What the model wrote itself is never a source.
        ChatMessage(role="assistant", content=f"I will read {FABRICATED}."),
    ]


def test_a_404_on_an_unseen_id_names_the_seen_id_sharing_its_prefix():
    hint = unseen_id_hint({"contract_id": FABRICATED}, _run_messages())
    assert hint is not None and ID_NOT_SEEN_MARKER in hint
    assert FABRICATED in hint and REAL in hint


def test_a_404_on_an_id_read_earlier_carries_no_hint():
    assert unseen_id_hint({"contract_id": REAL}, _run_messages()) is None
    assert with_unseen_id_hint(NOT_FOUND, True, {"contract_id": REAL}, _run_messages()) == NOT_FOUND


def test_an_error_that_is_no_not_found_and_a_success_are_left_alone():
    boom = "Error: OpenAEV error (HTTP 500): boom"
    assert with_unseen_id_hint(boom, True, {"contract_id": FABRICATED}, _run_messages()) == boom
    assert with_unseen_id_hint("{}", False, {"contract_id": FABRICATED}, _run_messages()) == "{}"


def test_the_hint_heads_the_error_and_keeps_its_error_prefix():
    # An integration error string (no is_error flag) keeps the ``Error`` prefix the loop reads.
    out = with_unseen_id_hint(NOT_FOUND, False, {"contract_id": FABRICATED}, _run_messages())
    assert out.startswith(f"Error: [{ID_NOT_SEEN_MARKER}]") and out.endswith(NOT_FOUND)
    flagged = with_unseen_id_hint(NOT_FOUND, True, {"contract_id": FABRICATED}, _run_messages())
    assert flagged.startswith(f"[{ID_NOT_SEEN_MARKER}]") and flagged.endswith(NOT_FOUND)


def test_the_agent_loop_records_the_friction_with_the_hint(monkeypatch):
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(frictions, "note_tool_error", lambda tool, content: seen.append((tool, content)))
    tc = ToolCall(id="9", name="get_openaev_injector_contract", arguments={"contract_id": FABRICATED})
    result = ToolResult(tool_call_id="9", content=NOT_FOUND, is_error=True)
    agent_loop._hint_unseen_id(tc, result, _run_messages())
    agent_loop._log_tool_result(tc, result)
    assert result.content.startswith(f"[{ID_NOT_SEEN_MARKER}]")
    assert seen and ID_NOT_SEEN_MARKER in seen[0][1] and REAL in seen[0][1]


def _record(evidence: str) -> dict:
    scope = frictions.make_scope(AGENT, user_id=USER, run_id=RUN)
    friction, _ = asyncio.run(
        frictions.record_friction(scope, kind="tool_error", tool="get_openaev_injector_contract", evidence=evidence)
    )
    return friction


def _dispose(friction: dict, friction_class: str, disposition: str, ref: str = "") -> dict:
    return asyncio.run(
        frictions.dispose_friction(
            friction["id"],
            agent_id=AGENT,
            user_id=USER,
            friction_class=friction_class,
            disposition=disposition,
            ref=ref,
        )
    )


@pytest.mark.parametrize(
    ("friction_class", "disposition"),
    [("knowledge", "accepted"), ("platform_acceptable", "accepted"), ("procedure", "accepted")],
)
def test_a_friction_on_an_unseen_id_cannot_be_accepted(store, friction_class, disposition):  # noqa: F811
    hinted = with_unseen_id_hint(NOT_FOUND, True, {"contract_id": FABRICATED}, _run_messages())
    friction = _record(hinted)
    with pytest.raises(ValueError, match="agent's own error"):
        _dispose(friction, friction_class, disposition)
    assert store.rows[0].disposition_kind is None


def test_a_friction_on_an_unseen_id_is_disposed_procedure(store):  # noqa: F811
    hinted = with_unseen_id_hint(NOT_FOUND, True, {"contract_id": FABRICATED}, _run_messages())
    friction = _record(hinted)
    done = _dispose(friction, "procedure", "skill_edit", "skill CTEM loop: ids taken verbatim")
    assert done["class"] == "procedure" and done["disposition"]["kind"] == "skill_edit"


def test_a_plain_404_friction_may_still_be_accepted(store):  # noqa: F811
    friction = _record(NOT_FOUND + f" ({uuid.uuid4()})")
    done = _dispose(friction, "knowledge", "accepted")
    assert done["disposition"]["kind"] == "accepted"
