"""#2686: a collected field reaches a write tool by reference only.

A run that holds converted rules in ``$collected`` hands them to a write tool
by path (``$collected.rules[i].pattern``), by ``collected_ref``, or through a
bulk tool that reads them server side. A byte-identical literal is bound to the
path it copies and reported; any other literal on a collected field (a near
copy, an unrelated rewrite, the target's current text) is refused with the
candidate paths by index. Before the collect, the same rule reads the items of
the completed tasks and the refusal asks for the collect.
"""

import pytest

from app.services.builtin_tools.handover import _collected_summary
from app.tools.agent_loop import (
    collected_literal_check,
    note_uncollected_items,
    resolve_collected_ref_object,
    uncollected_literal_error,
)
from app.tools.base import CallableToolExecutor, CompositeToolExecutor, ToolDefinition

_PATTERN = (
    "title: Suspicious PowerShell download cradle\n"
    "logsource:\n  product: windows\n  category: process_creation\n"
    "detection:\n  selection:\n    CommandLine|contains:\n      - 'IEX (New-Object Net.WebClient)'\n"
    "  condition: selection\n"
)
_DESCRIPTION = "Detects a PowerShell download cradle used by the intrusion set to stage its loader."
_SESSION = {
    "$collected": {
        "rules": {
            "_item_0": {
                "name": "cradle",
                "description": _DESCRIPTION,
                "pattern": _PATTERN,
                "source_indicator_ids": ["indicator--a"],
            },
            "_item_1": {"name": "other", "description": "x" * 60, "pattern": "y" * 200},
        }
    }
}


def test_near_copy_is_refused_with_candidates_by_index() -> None:
    retyped = _PATTERN.replace("Suspicious", "Malicious")
    bound, error = collected_literal_check({"pattern": retyped, "pattern_type": "sigma"}, _SESSION)
    assert bound == {}
    assert error is not None
    assert "$collected.rules[0].pattern" in error
    assert "$collected.rules[1].pattern" in error
    assert 'source_indicator_ids=["indicator--a"]' in error
    assert "NOT executed" in error
    assert "create_opencti_indicators_from_collected" in error


def test_unrelated_literal_is_refused() -> None:
    """An unrelated rewrite on a call that names the item (its name or its path) is refused."""
    rewritten = "index=main sourcetype=powershell | search CommandLine=*DownloadString* | stats count by host"
    _bound, error = collected_literal_check({"name": "cradle", "pattern": rewritten}, _SESSION)
    assert error is not None and "$collected.rules[0].pattern" in error
    _bound, error = collected_literal_check({"name": "$collected.rules[0].name", "pattern": rewritten}, _SESSION)
    assert error is not None and "allow_collected_free_text" in error


def test_own_text_on_a_field_sharing_a_name_passes() -> None:
    """A Grouping description written by the agent while $collected is held is not an item's text."""
    summary = "Threat hunt package: detection rules converted from the intrusion set's indicators."
    args = {"container_type": "Grouping", "name": "Hunt package", "description": summary, "context": "hunt"}
    assert collected_literal_check(args, _SESSION) == ({}, None)


_LONG_NAME = "Suspicious PowerShell download cradle spawned by an Office process"
_HUNT_SESSION = {
    "$collected": {
        "rules": [
            {
                "name": _LONG_NAME,
                "description": _DESCRIPTION,
                "pattern": _PATTERN,
                "source_indicator_ids": ["indicator--a"],
                "indicates_ids": ["malware--a"],
            }
        ]
    }
}
_MEMBERS = [["indicator--a"], ["malware--a"], ["report--z", "indicator--a", "malware--a"]]


@pytest.mark.parametrize("members", _MEMBERS)
def test_own_container_text_passes_whatever_its_members(members: list[str]) -> None:
    """#7205: a member list says what the container holds, not which item is written."""
    args = {
        "container_type": "Grouping",
        "name": "Q4 hunt package for the finance perimeter, second iteration",
        "description": "Threat hunt package: what was converted, what was left out, and where to deploy it first.",
        "object_ids": members,
    }
    assert collected_literal_check(args, _HUNT_SESSION) == ({}, None)


@pytest.mark.parametrize("members", [None, *_MEMBERS])
def test_near_copy_in_a_container_is_refused_with_or_without_members(members: list[str] | None) -> None:
    args: dict[str, object] = {
        "name": "Hunt package",
        "description": _DESCRIPTION.replace("stage its loader", "load its stager"),
    }
    if members is not None:
        args["object_ids"] = members
    _bound, error = collected_literal_check(args, _HUNT_SESSION)
    assert error is not None
    assert "What matched: the text resembles $collected.rules[0].description." in error


def test_typed_description_of_a_named_item_is_refused_and_says_what_matched() -> None:
    """``update_opencti_field`` on an item's id, with a text of the agent's own."""
    own = "Threat hunt package: what was converted, what was left out, and where to deploy it first."
    args = {"entity_id": "indicator--a", "key": "description", "value": own}
    _bound, error = collected_literal_check(args, _HUNT_SESSION)
    assert error is not None
    assert "What matched: argument 'entity_id' ('indicator--a') names the collected item $collected.rules[0]." in error


def test_stored_text_of_the_target_is_refused() -> None:
    """The indicator's current text (ratio < 0.75 to the item) is a literal too."""
    stored = "[process:command_line MATCHES 'IEX.*']" + " " * 10
    _bound, error = collected_literal_check({"id": "indicator--a", "key": "pattern", "value": stored}, _SESSION)
    assert error is not None
    assert "'value'" in error and "indicator--a" in error


def test_identical_literal_is_bound_to_its_path() -> None:
    bound, error = collected_literal_check({"pattern": _PATTERN, "description": _DESCRIPTION}, _SESSION)
    assert error is None
    assert bound == {
        "pattern": ("$collected.rules[0].pattern", _PATTERN),
        "description": ("$collected.rules[0].description", _DESCRIPTION),
    }


def test_short_values_and_fields_the_items_lack_pass() -> None:
    args = {
        "name": "cradle v2",
        "pattern_type": "sigma",
        "description": "A hand-written summary of the whole hunt package.",
    }
    assert collected_literal_check(args, _SESSION) == ({}, None)


def test_resolved_keys_are_not_checked() -> None:
    assert collected_literal_check({"pattern": "z" * 80}, _SESSION, {"pattern"}) == ({}, None)


def test_no_collected_no_check() -> None:
    assert collected_literal_check({"pattern": _PATTERN + " "}, {}) == ({}, None)
    assert collected_literal_check({"pattern": _PATTERN + " "}, None) == ({}, None)


def test_list_shaped_collected_and_quoted_key() -> None:
    session = {"$collected": {"my-rules": [{"pattern": _PATTERN}]}}
    _bound, error = collected_literal_check({"pattern": _PATTERN.replace("windows", "linux")}, session)
    assert error is not None
    assert '$collected["my-rules"][0].pattern' in error


def test_collected_ref_object_names_a_path() -> None:
    assert resolve_collected_ref_object({"collected_ref": {"output_key": "rules", "index": 3, "field": "pattern"}}) == (
        "$collected.rules[3].pattern"
    )
    assert resolve_collected_ref_object({"collected_ref": {"path": "$collected.rules[0]"}}) == "$collected.rules[0]"
    assert resolve_collected_ref_object({"$ref": "$collected.rules[1].name"}) == "$collected.rules[1].name"
    assert resolve_collected_ref_object({"collected_ref": {"output_key": "rules", "index": True}}) is None
    assert resolve_collected_ref_object("plain") is None


def test_write_before_collect_is_refused() -> None:
    session: dict[str, object] = {}
    rule = {"pattern": _PATTERN, "name": "x"}
    note_uncollected_items(session, "t1", {"rules": [rule]}, [rule])
    rewritten = "index=main sourcetype=powershell | search CommandLine=*DownloadString* | stats count by host"
    for arguments in (
        {"pattern": _PATTERN},
        {"pattern": _PATTERN.replace("Suspicious", "Malicious")},
        {"name": "x", "pattern": rewritten},
    ):
        error = uncollected_literal_error("create_opencti_indicator", arguments, session)
        assert error is not None and "collect_task_results first" in error
    assert uncollected_literal_error("create_opencti_indicator", {"name": "x"}, session) is None
    assert uncollected_literal_error("create_opencti_indicator", {"pattern": _PATTERN}, {}) is None


def _loop_with_create_indicator() -> tuple[CompositeToolExecutor, list[dict[str, str]]]:
    executed: list[dict[str, str]] = []
    callable_exec = CallableToolExecutor()

    async def _create(name: str, pattern: str) -> str:
        executed.append({"name": name, "pattern": pattern})
        return "created indicator--1"

    callable_exec.register("create_opencti_indicator", _create)
    composite = CompositeToolExecutor()
    composite.add_tools(
        [
            ToolDefinition(
                name="create_opencti_indicator",
                description="Create an indicator",
                input_schema={
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "pattern": {"type": "string"}},
                    "required": ["name", "pattern"],
                },
                source="integration:opencti",
            )
        ],
        callable_exec,
    )
    return composite, executed


async def _run_loop(monkeypatch, pattern_arg: str, opt_out: bool = False):  # type: ignore[no-untyped-def]
    from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
    from app.tools import agent_loop as al
    from app.tools.base import ToolCall

    for name in ("_lf_start_llm_gen", "_lf_end_generation", "_lf_end_span", "_lf_end_tool_span"):
        monkeypatch.setattr(al, name, lambda *a, **kw: None)
    monkeypatch.setattr(al, "_lf_start_iter_span", lambda **kw: None)
    monkeypatch.setattr(al, "_lf_start_tool_span", lambda **kw: None)

    class _Scripted(BaseLLMProvider):
        provider_name = "stub"
        context_window = 100_000

        def __init__(self) -> None:
            self._script = [
                ChatResponse(
                    content="",
                    model="stub",
                    stop_reason="tool_calls",
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="create_opencti_indicator",
                            arguments={"name": "$collected.rules[0].name", "pattern": pattern_arg},
                        )
                    ],
                ),
                ChatResponse(content="done", model="stub"),
            ]

        async def chat(self, messages, model=None, tools=None, **kwargs):  # type: ignore[no-untyped-def,override]
            return self._script.pop(0)

        async def chat_stream(self, messages, **kwargs):  # type: ignore[no-untyped-def,override]
            yield ""

        async def embed(self, text, model=None):  # type: ignore[no-untyped-def]
            return [0.0]

        async def list_models(self):  # type: ignore[no-untyped-def]
            return []

    composite, executed = _loop_with_create_indicator()
    messages = [ChatMessage(role="user", content="go")]
    await al.run_agent_loop(
        llm=_Scripted(),
        messages=messages,
        tools=composite.all_tools,
        executor=composite,
        max_iterations=5,
        progressive_tools=False,
        session_vars={"$collected": {"rules": {k: dict(v) for k, v in _SESSION["$collected"]["rules"].items()}}},
        collected_free_text=opt_out,
    )
    results = [m.content for m in messages if m.role == "tool" and m.tool_call_id == "c1"]
    return executed, results


async def test_loop_refuses_a_retyped_pattern_and_does_not_execute(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    executed, results = await _run_loop(monkeypatch, _PATTERN.replace("process_creation", "process_create"))
    assert executed == []
    assert results and "$collected.rules[0].pattern" in results[0]


async def test_loop_passes_the_reference_verbatim(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    executed, results = await _run_loop(monkeypatch, "$collected.rules[0].pattern")
    assert executed == [{"name": "cradle", "pattern": _PATTERN}]
    assert results and results[0].startswith("created indicator--1")
    assert "Resolved by reference:" in results[0]
    assert "$collected.rules[0].pattern: " in results[0] and "sha256" in results[0]


async def test_loop_binds_an_identical_literal_and_says_so(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    executed, results = await _run_loop(monkeypatch, _PATTERN)
    assert executed == [{"name": "cradle", "pattern": _PATTERN}]
    assert "(bound from identical literal)" in results[0]


async def test_loop_opt_out_lets_free_text_through(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    executed, _results = await _run_loop(
        monkeypatch, "free text written by the agent on purpose, long enough", opt_out=True
    )
    assert executed == [{"name": "cradle", "pattern": "free text written by the agent on purpose, long enough"}]


def test_summary_lists_every_item_by_index() -> None:
    items = {
        f"_item_{i}": {
            "name": f"rule-{i}",
            "pattern_type": "sigma",
            "pattern": "p" * 500,
            "source_indicator_ids": [f"indicator--{i}"],
        }
        for i in range(13)
    }
    out = _collected_summary(items, 2, "rules")
    assert "Items by index:" in out
    for i in range(13):
        assert f"[{i}] name=rule-{i}" in out
        assert f'source_indicator_ids=["indicator--{i}"]' in out
    assert "pattern: 500 chars" in out
    assert "p" * 500 not in out
