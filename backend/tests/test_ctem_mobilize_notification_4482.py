# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#4482: a CTEM fleet with no Notification channel never promises a notice it cannot send.

The run of a member that routes work says when no member of the fleet holds an email,
chat or messaging source; the orchestrators word the mobilize options for what really
happens and hand an undone notice to a person as a decision of their own.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.agents import builtin_agents as ba
from app.services import fleet_source_holders as fsh

_PERSONAS = Path(ba.__file__).parent / "seed_data" / "agent_persona"

_CATALOG = {
    "jira": {"name": "Jira", "integration_types": ["ticketing"]},
    "slack": {"name": "Slack", "integration_types": ["messaging"]},
    "defender": {"name": "Microsoft Defender XDR", "integration_types": ["xdr", "edr"]},
}


def _loop(**kw: object) -> fsh.MemberSources:
    return fsh.MemberSources(agent_id="loop", name="Loop Orchestrator", **kw)  # type: ignore[arg-type]


def test_a_fleet_without_a_channel_holds_no_notification() -> None:
    members = [_loop(), fsh.MemberSources(agent_id="m", name="Mobilization", bindings={"jira": ["j"]})]
    assert fsh.holds_notification(members, _CATALOG) is False


def test_a_member_with_a_messaging_binding_holds_notification() -> None:
    members = [_loop(), fsh.MemberSources(agent_id="m", name="Mobilization", bindings={"slack": ["s"]})]
    assert fsh.holds_notification(members, _CATALOG) is True


def test_the_reader_own_channel_counts() -> None:
    assert fsh.holds_notification([_loop(template_bindings=["slack"])], _CATALOG) is True


def test_the_block_says_no_channel_even_when_no_source_is_held() -> None:
    block = fsh.render_block([], _CATALOG, notification_held=False)
    assert block.startswith(f"\n\n{fsh.FLEET_SOURCES_HEADER}")
    assert fsh.NO_NOTIFICATION_LINE in block
    assert "Sources held by the members" not in block


def test_the_no_channel_line_follows_the_held_sources() -> None:
    members = [fsh.MemberSources(agent_id="v", name="Validation", bindings={"defender": ["d"]})]
    block = fsh.render_block(fsh.source_holders(members, _CATALOG), _CATALOG, notification_held=False)
    assert "- EDR / XDR: Validation: Microsoft Defender XDR" in block
    assert block.rstrip().endswith(fsh.NO_NOTIFICATION_LINE)


def test_a_fleet_with_a_channel_keeps_the_block_as_before() -> None:
    assert fsh.render_block([], _CATALOG, notification_held=True) == ""
    members = [fsh.MemberSources(agent_id="v", name="Validation", bindings={"defender": ["d"]})]
    block = fsh.render_block(fsh.source_holders(members, _CATALOG), _CATALOG)
    assert fsh.NO_NOTIFICATION_LINE not in block


def test_the_line_forbids_an_option_promising_a_notice() -> None:
    line = fsh.NO_NOTIFICATION_LINE
    assert "No option of a decision you word promises that the fleet notifies" in line
    assert "drafted for a person to send, and to whom" in line


def test_both_orchestrators_word_mobilize_for_what_the_fleet_can_do() -> None:
    for name, key in (
        ("ctem-threat-response-orchestrator.md", "`ctem:f1:owner-notice:`"),
        ("ctem-vuln-prioritization-orchestrator.md", "`ctem:f2:owner-notice:`"),
    ):
        text = (_PERSONAS / name).read_text(encoding="utf-8")
        assert "when your run says no member holds a Notification channel" in text, name
        assert "no option says the fleet notifies or warns anyone" in text, name
        # The undone step is a person's decision, named on the case (#4482).
        assert f"file one decision keyed {key} followed by the case id for the approver" in text, name
        assert "the drafted notice and the recipients" in text, name
        # #5396: the gate closes only once its owner-notice card is filed, never over a refused card.
        assert "the mobilize gate item closes only once its owner-notice card is filed" in text, name
        assert "the mobilize gate item still closes" not in text, name


def test_the_coordinator_returns_the_unsent_notice() -> None:
    text = (_PERSONAS / "ctem-remediation-coordinator.md").read_text(encoding="utf-8")
    assert "`owner_notice` {`recipients`, `text`, `sent`: false}" in text


def test_the_coordinator_output_schema_accepts_the_unsent_notice() -> None:
    path = _PERSONAS.parent / "agent_output_schema" / "ctem-remediation-coordinator.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    notice = schema["properties"]["owner_notice"]
    assert notice["required"] == ["recipients", "text", "sent"]
    assert "owner_notice" not in schema["required"]
