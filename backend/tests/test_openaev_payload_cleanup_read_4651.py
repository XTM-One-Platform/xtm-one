"""The OpenAEV read tools show a payload's cleanup, prerequisites and arguments (xtm-one #4651).

An agent decides on the ``Cleanup:`` line whether a destructive payload leaves
its target clean, so a command payload always carries it: the command when
set, ``none`` when the API answered it empty, ``unknown`` when not returned.
"""

from __future__ import annotations

from typing import Any

from app.integrations.providers.openaev._common import (
    _fmt_arsenal_action,
    _fmt_injector_contract,
    _fmt_payload,
)

CLEANUP = r'reg.exe delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v Demo /f'

WITH_CLEANUP = {
    "payload_id": "p1",
    "payload_name": "Run key persistence",
    "payload_type": "Command",
    "command_executor": "cmd",
    "command_content": r'reg.exe add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v Demo /d x /f',
    "payload_cleanup_executor": "cmd",
    "payload_cleanup_command": CLEANUP,
    "payload_prerequisites": [
        {"executor": "psh", "get_command": "Install-Module X", "check_command": "Get-Module X"},
    ],
    "payload_arguments": [
        {"key": "value_name", "type": "text", "default_value": "Demo"},
        {"key": "hive", "type": "text"},
    ],
}


def _cleanup_line(text: str) -> str:
    return next(line for line in text.splitlines() if line.startswith("  Cleanup:"))


def test_get_shows_the_cleanup_executor_and_command() -> None:
    out = _fmt_payload(WITH_CLEANUP, detailed=True)
    assert "  Cleanup: cmd: reg.exe delete " in out


def test_the_list_cleanup_is_cut_at_300_characters_with_the_marker() -> None:
    long = dict(WITH_CLEANUP, payload_cleanup_command="x" * 500)
    assert _cleanup_line(_fmt_payload(long)) == (
        "  Cleanup: cmd: " + "x" * 300 + " ... [truncated, 200 more characters: "
        "read it in full with manage_openaev_payload action=get payload_id=p1]"
    )
    assert _cleanup_line(_fmt_payload(long, detailed=True)) == "  Cleanup: cmd: " + "x" * 500


def test_a_command_payload_without_cleanup_reads_none() -> None:
    for empty in (None, "", "   "):
        payload = dict(WITH_CLEANUP, payload_cleanup_command=empty, payload_cleanup_executor=None)
        assert "  Cleanup: none" in _fmt_payload(payload, detailed=True)


def test_a_cleanup_field_not_returned_is_unknown_never_none() -> None:
    payload = {k: v for k, v in WITH_CLEANUP.items() if not k.startswith("payload_cleanup")}
    out = _fmt_payload(payload)
    assert "Cleanup: none" not in out
    assert "  Cleanup: unknown" in out


def test_a_non_command_payload_without_cleanup_has_no_line() -> None:
    out = _fmt_payload({"payload_id": "f1", "payload_name": "drop", "payload_type": "FileDrop"})
    assert "Cleanup:" not in out


def test_get_lists_prerequisites_and_arguments() -> None:
    out = _fmt_payload(WITH_CLEANUP, detailed=True)
    assert "  Prerequisites:\n    - psh; get: Install-Module X; check: Get-Module X" in out
    assert "  Arguments:\n    - value_name (text), default: Demo\n    - hive (text)" in out


def test_the_list_form_stays_short_but_keeps_the_cleanup_line() -> None:
    out = _fmt_payload(WITH_CLEANUP)
    assert "  Cleanup: cmd: reg.exe delete " in out
    assert "Prerequisites:" not in out
    assert "Arguments:" not in out


def test_payload_read_and_arsenal_get_agree_on_cleanup_presence() -> None:
    action = {
        "injector_contract_id": "c1",
        "action_name": "Run key persistence",
        "command_executor": "cmd",
        "command_content": WITH_CLEANUP["command_content"],
        "action_cleanup_executor": "cmd",
        "action_cleanup_command": CLEANUP,
        "action_prerequisites": WITH_CLEANUP["payload_prerequisites"],
        "action_arguments": WITH_CLEANUP["payload_arguments"],
        "action_expectations": [],
    }
    payload_line = _cleanup_line(_fmt_payload(WITH_CLEANUP, detailed=True))
    arsenal = _fmt_arsenal_action(action, detailed=True)
    assert payload_line in arsenal
    assert "  Prerequisites:" in arsenal and "  Arguments:" in arsenal

    no_cleanup = dict(action, action_cleanup_command=None, action_cleanup_executor=None)
    bare = dict(WITH_CLEANUP, payload_cleanup_command=None, payload_cleanup_executor=None)
    assert "  Cleanup: none" in _fmt_arsenal_action(no_cleanup, detailed=True)
    assert "  Cleanup: none" in _fmt_payload(bare, detailed=True)


def test_arsenal_summary_and_native_action_carry_no_cleanup_line() -> None:
    assert "Cleanup:" not in _fmt_arsenal_action({"injector_contract_id": "c1", "action_name": "x"})
    assert "Cleanup:" not in _fmt_arsenal_action(
        {"injector_contract_id": "c2", "action_name": "Nmap", "action_expectations": []}, detailed=True
    )


def test_injector_contract_shows_the_embedded_payload_cleanup() -> None:
    payload: dict[str, Any] = {
        "payload_id": "p1",
        "command_executor": "cmd",
        "payload_cleanup_executor": "cmd",
        "payload_cleanup_command": CLEANUP,
    }
    contract: dict[str, Any] = {
        "injector_contract_id": "c1",
        "injector_contract_labels": {"en": "Run key persistence"},
        "injector_contract_payload": payload,
    }
    assert "  Cleanup: cmd: reg.exe delete " in _fmt_injector_contract(contract)
    payload["payload_cleanup_command"] = None
    assert "  Cleanup: none" in _fmt_injector_contract(contract)
    del payload["payload_cleanup_command"]
    assert "Cleanup:" not in _fmt_injector_contract(contract)
