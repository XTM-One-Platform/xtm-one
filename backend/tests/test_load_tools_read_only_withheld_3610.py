"""``load_tools`` names a read-only binding's write tool as withheld, never unknown (#3610).

A write tool of a read-only binding is dropped from what the model sees and
refused by name (``withhold_write_tools``). The tool gate the loop builds reads
the executor's refusals through ``_executor_withheld``, so a request for that
name answers "Withheld from this turn ..., because <reason>" naming the
read-only binding, while a truly unknown name stays unknown.
"""

from __future__ import annotations

import pytest
from app.services.integration_read_only import (read_only_withheld_reason,
                                                withhold_tools,
                                                withhold_write_tools)
from app.tools.agent_loop import _executor_withheld
from app.tools.base import (CallableToolExecutor, CompositeToolExecutor,
                            ScopedToolExecutor, ToolCall, ToolDefinition)
from app.tools.tool_gating import build_tool_gate

_LABEL = "Microsoft Defender XDR"
_NAMES = ("list_defender_detection_rules", "create_defender_detection_rule")


def _definition(name: str) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=name,
        input_schema={"type": "object"},
        source="integration:defender",
        source_label=_LABEL,
    )


def _read_only_composite() -> CompositeToolExecutor:
    executor = CallableToolExecutor()

    async def _handler(**_kwargs: object) -> str:
        return "done"

    for name in _NAMES:
        executor.register(name, _handler)
    kept = withhold_write_tools([_definition(n) for n in _NAMES], executor, integration_label=_LABEL)
    composite = CompositeToolExecutor()
    composite.add_tools(kept, executor)
    return composite


@pytest.mark.parametrize("scoped", [False, True])
def test_load_tools_names_the_read_only_write_tool_withheld_with_its_reason(scoped: bool) -> None:
    composite = _read_only_composite()
    executor = ScopedToolExecutor(composite, composite.all_tools) if scoped else composite
    withheld = _executor_withheld(executor)
    assert withheld == {"create_defender_detection_rule": read_only_withheld_reason(_LABEL)}

    gate = build_tool_gate(composite.all_tools, enabled=True, min_tools=1, withheld=withheld)
    assert gate is not None
    reveal = gate.reveal([], ["create_defender_detection_rule", "no_such_tool"])
    assert set(reveal.withheld_tools) == {"create_defender_detection_rule"}
    assert "read-only" in reveal.withheld_tools["create_defender_detection_rule"]
    assert _LABEL in reveal.withheld_tools["create_defender_detection_rule"]
    assert reveal.unknown_tools == ["no_such_tool"]

    text = gate.describe_reveal(reveal)
    assert "Withheld from this turn (they cannot be loaded): create_defender_detection_rule, because" in text
    assert "integration_read_only" in text
    assert "Unknown tool name(s) ignored: no_such_tool." in text
    assert "create_defender_detection_rule." not in text.split("Unknown tool name(s) ignored:")[-1]


async def test_the_call_is_still_refused_with_the_read_only_message() -> None:
    composite = _read_only_composite()
    scoped = ScopedToolExecutor(composite, composite.all_tools)
    refused = await scoped.execute_tool(ToolCall(id="1", name="create_defender_detection_rule", arguments={}))
    assert refused.is_error
    assert refused.content.startswith("Refused: create_defender_detection_rule writes to Microsoft Defender XDR")


def test_a_withhold_reason_wins_over_a_refusal_reason() -> None:
    composite = _read_only_composite()
    composite.withhold(["create_defender_detection_rule"], "kept out for this turn", registered=True)
    assert _executor_withheld(composite)["create_defender_detection_rule"] == "kept out for this turn"


def test_a_refusal_without_a_reason_is_named_by_its_message() -> None:
    executor = CallableToolExecutor()
    message = "Error: this tool is not served here."
    kept = withhold_tools(
        [_definition("create_defender_detection_rule")], executor, {"create_defender_detection_rule": message}
    )
    assert kept == []
    composite = CompositeToolExecutor()
    composite.add_tools([], executor)
    assert _executor_withheld(composite) == {"create_defender_detection_rule": "Error: this tool is not served here"}


def test_a_name_registered_later_is_no_longer_withheld() -> None:
    composite = _read_only_composite()
    executor = CallableToolExecutor()

    async def _handler(**_kwargs: object) -> str:
        return "done"

    executor.register("create_defender_detection_rule", _handler)
    composite.add_tools([_definition("create_defender_detection_rule")], executor)
    assert "create_defender_detection_rule" not in _executor_withheld(composite)
    assert "create_defender_detection_rule" not in composite.refusal_reasons


def test_an_executor_without_refusals_withholds_nothing() -> None:
    assert _executor_withheld(object()) == {}
