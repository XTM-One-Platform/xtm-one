"""The detailed OpenAEV payload and arsenal reads show the command whole (xtm-one #5943).

A payload update replaces ``command_content`` whole, so an agent that writes
back what it read must have read all of it: ``get_openaev_payload`` and the
threat arsenal ``get`` print the description, command and cleanup in full,
and a list line that keeps a short head ends with the standard cut marker
naming the full read.
"""

from __future__ import annotations

from app.integrations.providers.openaev._common import (
    _DETAILED_TEXT_CHARS,
    _fmt_arsenal_action,
    _fmt_payload,
)
from app.integrations.providers.openaev.testing import payload_update_outcome

COMMAND = "echo step && " * 69 + "exit 0"
CLEANUP = "rm -f /tmp/marker && " * 43 + "exit 0"
DESCRIPTION = "Checks the endpoint control. " * 32
MARKER = "read it in full with manage_openaev_payload action=get payload_id=p1]"

PAYLOAD = {
    "payload_id": "p1",
    "payload_name": "Long command",
    "payload_type": "Command",
    "payload_description": DESCRIPTION,
    "command_executor": "bash",
    "command_content": COMMAND,
    "payload_cleanup_executor": "bash",
    "payload_cleanup_command": CLEANUP,
}


def _line(text: str, head: str) -> str:
    return next(line for line in text.splitlines() if line.startswith(head))


def test_fixtures_are_long() -> None:
    assert len(COMMAND) >= 900
    assert len(CLEANUP) >= 900
    assert len(DESCRIPTION.strip()) >= 900


def test_get_payload_shows_command_cleanup_and_description_in_full() -> None:
    out = _fmt_payload(PAYLOAD, detailed=True)
    assert _line(out, "  Command:") == f"  Command: {COMMAND}"
    assert _line(out, "  Cleanup:") == f"  Cleanup: bash: {CLEANUP}"
    assert _line(out, "  Description:") == f"  Description: {DESCRIPTION}"
    assert "truncated" not in out


def test_list_payload_cuts_each_long_field_with_the_marker() -> None:
    out = _fmt_payload(PAYLOAD)
    for head in ("  Command:", "  Cleanup:", "  Description:"):
        line = _line(out, head)
        assert line.endswith(MARKER), head
        assert "... [truncated, " in line
        assert len(line) < 500


def test_detailed_read_still_marks_a_text_past_the_large_cap() -> None:
    huge = dict(PAYLOAD, command_content="y" * (_DETAILED_TEXT_CHARS + 10))
    line = _line(_fmt_payload(huge, detailed=True), "  Command:")
    assert line.endswith(f"... [truncated, 10 more characters: {MARKER}")


def test_arsenal_get_shows_the_command_in_full() -> None:
    action = {
        "injector_contract_id": "c1",
        "action_name": "Long command",
        "command_executor": "bash",
        "command_content": COMMAND,
        "action_cleanup_executor": "bash",
        "action_cleanup_command": CLEANUP,
        "action_expectations": [],
        "action_payload": {"payload_id": "p1", "payload_type": "Command"},
    }
    out = _fmt_arsenal_action(action, detailed=True)
    assert _line(out, "  Executor:") == "  Executor: bash"
    assert _line(out, "  Command:") == f"  Command: {COMMAND}"
    assert _line(out, "  Cleanup:") == f"  Cleanup: bash: {CLEANUP}"
    assert "Command:" not in _fmt_arsenal_action(action)


def test_arsenal_get_reads_the_command_from_the_embedded_payload() -> None:
    action = {
        "injector_contract_id": "c1",
        "action_name": "Long command",
        "action_expectations": [],
        "action_payload": {"payload_id": "p1", "payload_type": "Command", "command_content": COMMAND},
    }
    assert f"  Command: {COMMAND}" in _fmt_arsenal_action(action, detailed=True)


def test_a_command_update_echoes_the_stored_length() -> None:
    requested = {"command_content": COMMAND}
    answered = {"payload_id": "p1", "command_content": COMMAND}
    text = payload_update_outcome("p1", requested, answered)
    assert text == f"Updated payload p1. Stored command: {len(COMMAND)} characters."
    assert payload_update_outcome("p1", {"payload_description": "x"}, {"payload_id": "p1"}) == "Updated payload p1."
