"""#3519: the built-in agents copy platform links from tool results.

A link the model composes from a base URL and an id it never read (a short
id prefix in a delegation brief, a doubled host) is a dead reference in the
deliverable. The prompts that used to ask for a composed link now ask for the
`link` / `url` a tool returned, and the Hunt Creator passes full ids only.
"""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents

SEED = Path(builtin_agents.__file__).parent / "seed_data"


def _read(*parts: str) -> str:
    return SEED.joinpath(*parts).read_text(encoding="utf-8")


def test_the_exposure_briefing_copies_the_link_a_tool_returned():
    prompt = builtin_agents._EXPOSURE_BRIEFING_PROMPT
    assert "copied verbatim" in prompt
    assert "/dashboard/id/ID" not in prompt, "no instruction to compose a resolver link"
    url = builtin_agents._EXPOSURE_BRIEFING_SCHEMA["properties"]["key_findings"]["items"]["properties"]["source_ref"][
        "properties"
    ]["url"]["description"]
    assert "base URL + the entity id" not in url
    assert "returned for it in this run" in url


def test_the_rule_converter_and_its_skills_never_build_a_platform_link():
    assert "Links are copied, never built" in _read("agent_persona", "opencti-detection-rule-converter.md")
    for skill in ("cti-sigma-writing.md", "cti-kql-writing.md", "cti-yara-writing.md"):
        assert "never build one from a base URL and an id" in _read("skill_content", skill), skill


def test_the_hunt_creator_passes_full_ids_and_their_links():
    persona = _read("agent_persona", "opencti-threat-hunt-creator.md")
    assert "never a shortened prefix" in persona
    assert "the `link` that tool returned" in persona
