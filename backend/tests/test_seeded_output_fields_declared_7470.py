# SPDX-License-Identifier: Apache-2.0

"""Every output field a seeded persona names is declared in its strict output schema (#7470).

A strict schema (``additionalProperties: false``) drops an undeclared field with no message, before
the finalize tool runs: a persona that asks for one asks for nothing. The agents are read from the
seed, whether their schema is a JSON file or a Python dict, so a new one is covered with no list to
keep. The Python schemas of the desks are open today, and their personas have no Output section:
they drop nothing, and are held to the rule the day one of them becomes strict.
"""

from __future__ import annotations

import copy
import re
from typing import Any

import pytest

from app.agents.builtin_agents import BUILTIN_AGENTS
from app.agents.seed import _resolve_seed_content, _resolve_seed_schema
from app.services.builtin_allowed_tools import builtin_group_ids, builtin_group_known_functions
from tests.test_cti_pack import _registered_integration_tool_names

_OUTPUT_SECTION = re.compile(r"(?ms)^#+ [^\n]*\bOutput\b[^\n]*\n(.*?)(?=^#+ |\Z)")
_FENCE = re.compile(r"(?ms)^```\w*\n(.*?)^```")
_FENCED_KEY = re.compile(r'"([A-Za-z_]\w*)"\s*:')
_NAMED = re.compile(r"`([a-z][a-z0-9_]*)`")
_JSON_WORDS = frozenset({"true", "false", "null"})


def _schema_words(node: Any, fields: set[str], values: set[str]) -> None:
    """The field names and the enum values *node* declares, at any depth."""
    if isinstance(node, dict):
        properties = node.get("properties")
        fields.update(properties if isinstance(properties, dict) else ())
        enum = node.get("enum")
        values.update(v for v in (enum if isinstance(enum, list) else ()) if isinstance(v, str))
        for value in node.values():
            _schema_words(value, fields, values)
    elif isinstance(node, list):
        for value in node:
            _schema_words(value, fields, values)


def _named_fields(section: str) -> set[str]:
    """The fields an Output section names: the keys of its JSON example, else its words in backticks."""
    fences = _FENCE.findall(section)
    if fences:
        return {key for fence in fences for key in _FENCED_KEY.findall(fence)}
    return set(_NAMED.findall(section))


def _undeclared(persona: str, schema: dict[str, Any], tools: frozenset[str]) -> set[str]:
    fields: set[str] = set()
    values: set[str] = set()
    _schema_words(schema, fields, values)
    named = {name for section in _OUTPUT_SECTION.findall(persona) for name in _named_fields(section)}
    return named - fields - values - tools - _JSON_WORDS


def _strict_agents() -> dict[str, tuple[str, dict[str, Any]]]:
    found: dict[str, tuple[str, dict[str, Any]]] = {}
    for agent in BUILTIN_AGENTS:
        schema = _resolve_seed_schema(agent.get("output_schema"))
        persona = _resolve_seed_content("agent_persona", agent.get("persona", agent["slug"])) or ""
        if schema and schema.get("additionalProperties") is False and _OUTPUT_SECTION.search(persona):
            found[agent["slug"]] = (persona, schema)
    return found


_STRICT = _strict_agents()


@pytest.fixture(scope="module")
def tools() -> frozenset[str]:
    builtin = {name for group in builtin_group_ids() for name in builtin_group_known_functions(group)}
    return frozenset(builtin | _registered_integration_tool_names())


@pytest.mark.parametrize("slug", sorted(_STRICT))
def test_every_output_field_a_persona_names_is_declared(slug: str, tools: frozenset[str]) -> None:
    persona, schema = _STRICT[slug]
    assert _undeclared(persona, schema, tools) == set(), "asked for by the persona, dropped by the strict schema"


@pytest.mark.parametrize(
    ("slug", "path", "field"),
    [
        ("ctem-threat-relevance-analyst", ("threats", "items"), "pir_id"),
        ("ctem-threat-relevance-analyst", ("threats", "items"), "name_match_cves"),
        ("ctem-risk-quantifier", (), "proposed_scenario"),
        ("ctem-risk-quantifier", (), "proposed_control_level"),
    ],
)
def test_a_field_left_out_of_the_schema_is_found(
    slug: str, path: tuple[str, ...], field: str, tools: frozenset[str]
) -> None:
    persona, schema = _STRICT[slug]
    schema = copy.deepcopy(schema)
    node = schema
    for step in path:
        node = node[step] if step == "items" else node["properties"][step]
    del node["properties"][field]
    assert field in _undeclared(persona, schema, tools)


def test_a_key_of_a_json_example_is_a_named_field() -> None:
    persona = '## Output\n```json\n{"kept": 1, "lost": 2}\n```\nNever a `rules` array.\n'
    schema = {"type": "object", "properties": {"kept": {"type": "integer"}}, "additionalProperties": False}
    assert _undeclared(persona, schema, frozenset()) == {"lost"}
