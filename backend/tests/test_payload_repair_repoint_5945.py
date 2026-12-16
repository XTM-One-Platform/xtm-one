"""An approved payload repair moves the case's inject to the new payload version (xtm-one #5945).

OpenAEV saves a content change of a local payload as a new payload version with
its own action; every inject keeps the old one. The threat arsenal update now
ends a repoint with a verdict line, and the Detection desk's repair_payload
passes repoint_injects and counts the repair applied only on that verified line.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from app.agents import openaev_detection_desk as desk
from app.integrations.providers.openaev import payload_repoint
from tests.test_openaev_arsenal_update_repoint_4965 import USAGES, _Api, _update


async def test_a_content_repair_moves_the_case_inject_and_says_verified(monkeypatch: Any) -> None:
    api = _Api("c2")
    content = await _update(monkeypatch, api, repoint_injects=True)
    assert "i1 'Sweep A', scenario Scn (s1): moved" in content
    assert api.injects["i1"]["inject_injector_contract"]["injector_contract_id"] == "c2"
    assert (
        f"{payload_repoint.REPOINT_VERIFIED} all 2 readable scenario inject(s) read back on the new action c2."
        in content
    )
    assert payload_repoint.REPOINT_NOT_VERIFIED not in content


async def test_a_refused_move_says_not_verified(monkeypatch: Any) -> None:
    api = _Api("c2", refuse={"i2"})
    content = await _update(monkeypatch, api, repoint_injects=True)
    assert "i2 'Sweep B', scenario Scn (s1): refused (HTTP 400" in content
    assert (
        f"{payload_repoint.REPOINT_NOT_VERIFIED} 1 of 2 scenario inject(s) not read back on c2; "
        "they still run the old version." in content
    )
    assert payload_repoint.REPOINT_VERIFIED not in content


async def test_an_unverified_read_back_is_not_verified(monkeypatch: Any) -> None:
    api = _Api("c2", unreadable_after_put={"i1"})
    content = await _update(monkeypatch, api, repoint_injects=True)
    assert f"{payload_repoint.REPOINT_NOT_VERIFIED} 1 of 2 scenario inject(s)" in content


async def test_an_atomic_testing_never_fails_the_verdict_and_hidden_usages_are_named(monkeypatch: Any) -> None:
    readable = cast(list[Any], USAGES["payload_usages"])
    usages = {
        "payload_usages": [
            *readable,
            {"usage_type": "atomic_testing", "usage_id": "a1", "usage_name": "Lone test"},
        ],
        "payload_usages_hidden_count": 1,
    }
    content = await _update(monkeypatch, _Api("c2", usages=usages), repoint_injects=True)
    assert (
        f"{payload_repoint.REPOINT_VERIFIED} all 2 readable scenario inject(s) read back on the new action c2; "
        "1 usage(s) the credential cannot read were not moved." in content
    )


async def test_an_in_place_edit_is_unchanged_and_carries_no_verdict(monkeypatch: Any) -> None:
    api = _Api("c1")
    content = await _update(monkeypatch, api, repoint_injects=True)
    assert content.startswith("Updated threat arsenal action.\n")
    assert "Repoint" not in content
    assert not any("/injects/" in p for _, p in api.calls)


async def test_without_repoint_the_answer_has_no_verdict(monkeypatch: Any) -> None:
    content = await _update(monkeypatch, _Api("c2"))
    assert "pass repoint_injects=true" in content
    assert "Repoint" not in content


def test_the_desk_rule_names_the_tool_verdict_lines_word_for_word() -> None:
    rule = desk.PAYLOAD_REPAIR_REPOINT_RULE
    assert "repoint_injects=true" in rule
    assert f"'{payload_repoint.REPOINT_VERIFIED}'" in rule
    assert f"'{payload_repoint.REPOINT_NOT_VERIFIED}'" in rule
    assert "edited in place" in rule
    assert "never 'repair applied'" in rule


def test_both_repair_paths_of_the_desk_carry_the_rule() -> None:
    by_name = {a["name"]: a["prompt"] for a in desk.DETECTION_DESK_ASSIGNMENTS}
    # The repair applied at once (the gate does not wait), in Simulation finished.
    assert desk.PAYLOAD_REPAIR_REPOINT_RULE in by_name["Simulation finished"]
    assert "A repair not applied files the execution-failure item instead" in by_name["Simulation finished"]
    # The repair_payload answer, in Gate answered: completed done only once applied.
    answered = next(p for name, p in by_name.items() if "repair_payload" in p and name != "Simulation finished")
    assert desk.PAYLOAD_REPAIR_REPOINT_RULE in answered
    assert "or a repair not applied (#5945)" in answered
    assert "never completed done" in answered


def test_the_payload_creator_can_apply_a_delegated_repair_and_return_the_verdict() -> None:
    # Issue item 4: the creator persona must allow the repair update with repoint_injects=true and
    # return the update answer word for word, or the desk never sees the verdict line.
    persona = (
        Path(__file__).resolve().parents[1] / "app/agents/seed_data/agent_persona/openaev-payload-creator.md"
    ).read_text(encoding="utf-8")
    assert "## Payload repair delegated by the Detection validation desk (#5945)" in persona
    assert 'manage_openaev_threat_arsenal(action="update", action_id=PAYLOAD_ID, ..., repoint_injects=true)' in persona
    assert '"decision": "repair"' in persona
    assert "`update_answer` set to the update tool's answer **word for word**" in persona
    assert f"`{payload_repoint.REPOINT_VERIFIED}`" in persona
    assert f"`{payload_repoint.REPOINT_NOT_VERIFIED}`" in persona
    assert "never `update` a shared original outside a delegated repair" in persona
    assert "`repair` only for a delegated payload repair" in persona


def test_the_desk_asks_for_the_repair_item_the_creator_returns() -> None:
    by_name = {a["name"]: a["prompt"] for a in desk.DETECTION_DESK_ASSIGNMENTS}
    answered = next(p for name, p in by_name.items() if "repair_payload" in p and name != "Simulation finished")
    assert "its item decision repair, field update_answer" in answered
