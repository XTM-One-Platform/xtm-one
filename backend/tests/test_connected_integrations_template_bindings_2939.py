"""Template-bound integrations are listed as connected (#2939).

The system prompt's "Connected integrations" block was built from the agent's
direct bindings only, so an agent bound by template to OpenCTI / OpenAEV told
its model nothing about them and a CTEM stage analyst reported them as not
connected. ``run_agent_chat`` now resolves the bindings once, before the
block, and lists the template bindings resolved for the acting person beside
the direct ones; the seeded stage analysts load a held group before calling a
product not connected and report an unread one in ``coverage.unread``.
"""

from __future__ import annotations

import inspect

from jsonschema import validate

from app.agents.builtin_agents import (
    _STAGE_ASSESSMENT_SCHEMA,
    _STAGE_DEFS,
    _stage_persona,
    _stage_prompt,
)
from app.services import agent_chat


def _builder_source() -> str:
    return inspect.getsource(agent_chat.run_agent_chat)


def test_bindings_are_resolved_once_before_the_connected_integrations_block():
    source = _builder_source()
    assert source.count("await resolve_agent_integration_bindings(") == 1
    resolved = source.index("await resolve_agent_integration_bindings(")
    block = source.index('"\\nConnected integrations:\\n"')
    tools = source.index("effective_bindings: dict[str, str] = _resolved_bindings.bindings")
    assert resolved < block < tools


def test_the_block_lists_template_bindings_resolved_for_the_person():
    source = _builder_source()
    # The resolved template slots feed the integration fetch and the listing.
    assert "integ_uuids.extend(uuid.UUID(_iid) for _iid in _template_resolved.values())" in source
    assert "for provider, iid in _listed_bindings:" in source
    # A session selection replaces the bindings: no template slot is listed then.
    assert "if session_integration_ids is None" in source
    # An unresolved template keeps its missing-integration warning.
    assert "The following required integrations are " in source


def test_the_block_lists_only_the_direct_bindings_the_turn_resolved():
    """What the agent withholds from the person, or what its owner lost, is
    never listed: its name, URL and description stay out of the turn."""
    source = _builder_source()
    assert "_listed_bindings: list[tuple[str, str]] = list(_direct_resolved)" in source
    assert "for _slot, _iid in _resolved_bindings.bindings.items()" in source
    assert "for provider, integ_ids in (agent.integration_bindings or {}).items()" not in source


def test_a_provider_pinned_to_an_account_lists_no_template_pick():
    """An agent account's turn pins a provider to the account it operates
    (``pin_bindings``): the template pick it replaces is never listed."""
    source = _builder_source()
    assert 'and _slot.split("#", 1)[0] not in _pinned_providers' in source
    assert source.index("_pinned_providers = ") < source.index("_pinned = await pin_bindings(")


def test_a_load_tools_group_is_said_to_be_connected():
    assert "An integration group offered through load_tools is connected" in _builder_source()


def test_stage_analysts_load_a_held_group_before_calling_a_product_not_connected():
    for d in _STAGE_DEFS:
        persona, prompt = _stage_persona(d), _stage_prompt(d)
        assert "load that group before setting its coverage flag to false" in persona, d["key"]
        assert "coverage.unread" in persona, d["key"]
        assert "coverage.unread" in prompt, d["key"]


def test_coverage_unread_is_optional_and_carries_the_error():
    base = {
        "stage": "validation",
        "headline": "h",
        "assessment": "a",
        "score_read": "unknown",
        "recommended_action": "r",
    }
    validate({**base, "coverage": {"opencti": True, "openaev": True}}, _STAGE_ASSESSMENT_SCHEMA)
    validate(
        {**base, "coverage": {"opencti": True, "openaev": False, "unread": ["openaev: timeout"]}},
        _STAGE_ASSESSMENT_SCHEMA,
    )
    assert "unread" not in _STAGE_ASSESSMENT_SCHEMA["properties"]["coverage"]["required"]
