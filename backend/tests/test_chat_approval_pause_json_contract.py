"""A chat turn that pauses for approval has no answer for the output contract to judge.

The no-channel pause returns the approval prompt as text. The contract used to
judge that text: an agent with a JSON output format sent it through the schema
repair, whose corrective call replayed the open tool call and got a provider
400 (RFC-XONE-0009, EXP-001).
"""

from __future__ import annotations

from app.llm.base import ChatResponse
from app.services.agent_chat import APPROVAL_PAUSE_STOP_REASON, answer_is_judged


def test_an_approval_pause_is_not_judged():
    pause = ChatResponse(
        content="Approval required before running: send_email",
        model="stub",
        stop_reason=APPROVAL_PAUSE_STOP_REASON,
    )
    assert answer_is_judged(pause) is False


def test_a_json_answer_is_judged():
    answer = ChatResponse(content='{"x": "y"}', model="stub", stop_reason="end_turn")
    assert answer_is_judged(answer) is True


def test_a_text_answer_is_judged():
    answer = ChatResponse(content="plain text", model="stub", stop_reason="end_turn")
    assert answer_is_judged(answer) is True


def test_the_approval_handler_tags_its_pause_and_the_gate_reads_the_tag():
    """Wiring guard: the no-channel handler tags its response, and the contract gate reads the tag."""
    import inspect

    from app.services.agent_chat import run_agent_chat

    source = inspect.getsource(run_agent_chat)
    assert "stop_reason=APPROVAL_PAUSE_STOP_REASON" in source, (
        "the approval pause is not tagged, so the output contract would judge its prompt"
    )
    assert "answer_is_judged(response)" in source, "the output contract gate no longer checks the tag"
