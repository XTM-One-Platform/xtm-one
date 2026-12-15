"""The exposure briefing names things, never by internal id (#3577)."""

from __future__ import annotations

import json

import pytest
from app.agents.builtin_agents import (_EXPOSURE_BRIEFING_PROMPT,
                                       _EXPOSURE_BRIEFING_SCHEMA)
from app.api.v1 import ctem_metrics
from app.services.readable_ids import (internal_ids, scrub_internal_ids,
                                       scrub_prose)


def test_prompt_and_schema_carry_the_rule() -> None:
    assert "NAMES, NEVER INTERNAL IDS" in _EXPOSURE_BRIEFING_PROMPT
    assert "never by an internal id" in _EXPOSURE_BRIEFING_SCHEMA["properties"]["key_findings"]["description"]


@pytest.mark.parametrize(
    "text",
    [
        "case 96ba1fe7",
        "decision 79537392",
        "sim 3f864b83",
        "scenario a838c89a",
        "finding 3ddd0ec",
        "Answer SLA-breach decision 79537392 with 'act now'",
        "the run 0f3b2c1d-1111-4222-8333-444455556666 stopped",
        "launch a838c89a today",
        "Hosts web01 and case a1b2c3 is open",
        "endpoint cafe1234, decision 79537392",
    ],
)
def test_an_internal_id_is_flagged(text: str) -> None:
    assert internal_ids(text)


@pytest.mark.parametrize(
    "text",
    [
        "CVE-2026-125350",
        "ITS-503",
        "T1090.001",
        "148.113.226.191",
        "157.0.8103.50",
        "RDP 3389, msrpc 135 and vmrdp 2179 on hyperv.dev.filigran.io",
        "CERT-FR CERTFR-2026-AVI-1653",
        "SLA ends 2026-11-30 06:26Z",
        "see https://ctem.one.filigran.io/ctem/cases/96ba1fe7-0000-4000-8000-000000000001",
        "[the Chrome case](https://ctem.one.filigran.io/ctem/cases/96ba1fe7)",
        "a 151 hosts case",
        "report " + "ab12" * 16,
        "sample " + "cd34" * 10 + " and report " + "ef56" * 8,
        "The endpoint cafe1234 is exposed on RDP 3389",
        "host cafe1234 and hosts web01, db02",
        "hosts cafe1234, deadbeef2 and abc1234f are exposed",
        "endpoints cafe1234 / deadbeef2 & abc1234f",
    ],
)
def test_a_public_identifier_is_kept(text: str) -> None:
    assert internal_ids(text) == []
    assert scrub_internal_ids(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The most urgent item is CTEM case 96ba1fe7.", "The most urgent item is CTEM case."),
        ("Answer decision 79537392 with 'act now'.", "Answer the decision with 'act now'."),
        ("Case 96ba1fe7 is in remediating.", "The case is in remediating."),
        ("Delete the duplicate scenario 8d69a743.", "Delete the duplicate scenario."),
        ("Add parsers to arsenal actions 77efec4b and ffa137b2.", "Add parsers to arsenal actions."),
        ("OpenAEV sim 424dd336 ('Chisel tunneling') ran", "OpenAEV sim ('Chisel tunneling') ran"),
    ],
)
def test_the_scrub_keeps_the_noun(text: str, expected: str) -> None:
    out = scrub_internal_ids(text)
    assert out == expected
    assert internal_ids(out) == []


def test_an_object_noun_ends_a_host_list() -> None:
    out = scrub_internal_ids("Hosts web01 and case a1b2c3 is open")
    assert "a1b2c3" not in out
    assert "web01" in out
    assert internal_ids(out) == []


def test_links_ids_and_enums_are_left_untouched() -> None:
    briefing = {
        "headline": "Case 96ba1fe7 still open",
        "severity": "high",
        "key_findings": [
            {
                "title": "Decision 79537392 waits",
                "source_ref": {"label": "Chrome case", "url": "https://x.example.io/ctem/cases/96ba1fe7"},
                "case_id": "96ba1fe7",
            }
        ],
    }
    out = scrub_prose(briefing)
    assert out["headline"] == "The case still open"
    assert out["key_findings"][0]["title"] == "The decision waits"
    assert out["key_findings"][0]["source_ref"]["url"] == "https://x.example.io/ctem/cases/96ba1fe7"
    assert out["key_findings"][0]["case_id"] == "96ba1fe7"


def test_the_page_reads_a_stored_briefing_without_ids() -> None:
    raw = json.dumps({"headline": "Close case 96ba1fe7", "summary": "sim 3f864b83 errored."})
    parsed = ctem_metrics._parse_briefing(raw)
    assert parsed is not None
    assert parsed["headline"] == "Close the case"
    assert internal_ids(parsed["summary"]) == []
