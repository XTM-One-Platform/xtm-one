# SPDX-License-Identifier: Apache-2.0

"""No tool became easier to run when its class moved to its definition (#6761).

Whether a call asks a person first, whether a read-only binding keeps a tool,
whether the loop repeats it and which approval gate holds it are read from the
effects of the tool. ``data/tool_classes.tsv`` holds the class of every tool as
it was read from its name; each one still answers the same, or stricter with
the reason in :data:`STRICTER`.
"""

from __future__ import annotations

import pytest

from app.services.tool_classification import definition_tool_type, effects_of
from app.services.tool_effects_index import known_tool_type, mcp_tool_effects
from app.tools.base import ToolDefinition
from app.tools.effects import Effects, effects_of_method
from tests import tool_class_census as census

_SAID = "a write its definition says changes state, whose verb the word lists did not know"
_ANY_WRITE = "the HTTP method says a write, not that it only adds or may be repeated: the client is told the worst"

#: ``{(column, class before, class now): why it is stricter}``. No entry for ``approval`` or
#: ``badge``: the tools that run without a person are exactly the ones that did.
STRICTER: dict[tuple[str, str, str], str] = {
    ("named_write", "-", "named"): _SAID,
    ("workset", "workset", "-"): _SAID,
    ("mcp", "-", "destructive"): _ANY_WRITE,
    ("mcp", "destructive+idempotent", "destructive"): _ANY_WRITE,
}

#: The tools whose approval gate is higher than the one a word of their name gave.
HIGHER_GATE = {
    "reset_odoo_journal_entry_to_draft": "it takes a posted entry back; the word draft made it a mark",
    "resolve_abusech_malware_label": "it asks like the other lookups; the word label made it a mark",
}


def test_every_tool_keeps_its_class() -> None:
    before = census.read_snapshot()
    tools = census.known_tools()
    assert len(before) > 4_000
    # A tool removed since has no class to keep; the bulk of them must still be there to compare.
    assert len(before.keys() & tools.keys()) > 0.9 * len(before)

    changed: list[str] = []
    for name in sorted(before.keys() & tools.keys()):
        now = census.classes_of(tools[name])
        for column, was, is_now in zip(census.COLUMNS, before[name], now, strict=True):
            if column == "source" or was == is_now or (column, was, is_now) in STRICTER:
                continue
            if (column, was, is_now) == ("impact", "low", "high") and name in HIGHER_GATE:
                continue
            changed.append(f"{name}: {column} {was} -> {is_now}")
    assert not changed, "The class of these tools changed:\n" + "\n".join(changed)


def test_every_definition_of_one_name_keeps_the_class_of_the_name() -> None:
    """The snapshot has one row per name: a second definition of a name must not be the looser one."""
    before = census.read_snapshot()
    asked = {name for name, row in before.items() if row[census.COLUMNS.index("approval")] == "write"}
    definitions = [tool.definition for tool in (*census.integration_tools(), *census.builtin_tools())]
    definitions += [definition for definition in census.written_definitions() if definition.effects]
    assert not sorted({d.name for d in definitions if d.name in asked and effects_of(d).access == "read"})


#: The one read that asks when only its name is known (an activation check, a rehearsal of a run): a
#: built-in tool is not looked up by name, and no word of this one says it reads.
ASKS_BY_NAME = {"render_chart"}


def test_a_tool_known_by_its_name_alone_keeps_its_class() -> None:
    access = census.COLUMNS.index("approval")
    before = {name: row[access] for name, row in census.read_snapshot().items()}
    now = {name: known_tool_type(name) for name in before}
    assert not sorted(name for name, was in before.items() if was == "write" and now[name] == "read")
    assert {name for name, was in before.items() if was == "read" and now[name] == "write"} == ASKS_BY_NAME


#: The definitions of tools the platform does not define: nothing it could declare, so each is read
#: from its name. A tool of the platform never goes here.
SOMEBODY_ELSES = [
    "a2a/client/tool.py: name",
    "a2a/client/tool.py: tool_name_for(integration, target, taken=taken)",
    "api/v1/llm_proxy.py: func.get('name', '')",
    "integrations/providers/openapi.py: name",
    "services/builtin_tools/loaders.py: ct.name",
    "services/evaluation/training/trajectories.py: str(item['name'])",
    "services/flow_runner.py: tool.name",
    "services/integration_tools.py: tool_name",
    "services/integration_tools.py: tool_name",
]


def test_every_tool_of_the_platform_declares_its_effects() -> None:
    """A tool left out would be read from its name: declare ``effects`` beside its name (``app/tools/effects.py``)."""
    undeclared = sorted(name for name, tool in census.known_tools().items() if tool.definition.effects is None)
    assert not undeclared
    assert census.undeclared_definitions() == SOMEBODY_ELSES


@pytest.mark.parametrize("name", ["frobnicate", "poll_job", "", "cases"])
def test_a_tool_nobody_knows_asks(name: str) -> None:
    definition = ToolDefinition(name=name, description="")
    assert definition_tool_type(definition) == "write"
    assert known_tool_type(name) == "write"
    assert effects_of(definition).impact == "high"


@pytest.mark.parametrize(
    ("name", "access"),
    [
        ("get_report", "read"),
        ("get_or_create_report", "write"),
        ("reset_search_index", "write"),
        # The names of the old exceptions, on a tool server that is not the platform's.
        ("acme_graphql_query", "write"),
        ("run_metabase_query", "write"),
    ],
)
def test_a_tool_of_somebody_elses_server_is_read_from_its_name(name: str, access: str) -> None:
    assert definition_tool_type(ToolDefinition(name=name, description="")) == access


def test_a_server_can_only_make_its_tool_stricter() -> None:
    """``readOnlyHint: true`` is the server's word on itself: nothing that asked before runs on it."""
    assert mcp_tool_effects({"annotations": {"readOnlyHint": True}}) is None
    assert mcp_tool_effects({}) is None
    told = ToolDefinition(
        name="get_report", description="", effects=mcp_tool_effects({"annotations": {"readOnlyHint": False}})
    )
    assert definition_tool_type(told) == "write"


@pytest.mark.parametrize(
    ("method", "effects"),
    [
        ("get", Effects.READ),
        ("DELETE", Effects.DELETES),
        ("POST", Effects.CHANGES),
        ("", Effects.CHANGES),
        (None, Effects.CHANGES),
    ],
)
def test_an_operation_is_read_from_its_http_method(method: object, effects: object) -> None:
    assert effects_of_method(method) == effects
