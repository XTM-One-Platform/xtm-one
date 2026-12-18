"""A tool error answering a call to an invented tool name is never accepted (#6161).

Reproduction: CTEM loop members called ``search_ctem_cases_placeholder`` (no such tool),
the executor refused it, and the run disposed the resulting tool_error friction as
``platform_acceptable -> accepted``: the drift never reached friction triage.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.services import frictions
from app.tools.base import (
    TOOL_NOT_AVAILABLE_SENTINEL,
    UNKNOWN_TOOL_MARKER,
    _format_tool_not_found,
    describe_withheld,
)
from tests.test_frictions import AGENT, RUN, USER, published, store  # noqa: F401 - fixtures

NAMES = ["get_ctem_case", "list_ctem_cases", "search_jira_issues"]


def _unknown_refusal(name: str = "foo_placeholder") -> str:
    return _format_tool_not_found(f"Tool '{name}' {TOOL_NOT_AVAILABLE_SENTINEL}", name, NAMES)


def _record(evidence: str, kind: str = "tool_error") -> dict[str, Any]:
    scope = frictions.make_scope(AGENT, user_id=USER, run_id=RUN)
    assert scope is not None
    friction, _ = asyncio.run(frictions.record_friction(scope, kind=kind, tool="foo_placeholder", evidence=evidence))
    return friction


def _dispose(friction: dict[str, Any], friction_class: str, disposition: str, ref: str = "") -> dict[str, Any]:
    return asyncio.run(
        frictions.dispose_friction(
            friction["id"],
            agent_id=AGENT,
            user_id=USER,
            friction_class=friction_class,
            disposition=disposition,
            ref=ref,
        )
    )


def test_an_unregistered_name_is_marked_and_keeps_the_sentinel() -> None:
    message = _unknown_refusal()
    assert UNKNOWN_TOOL_MARKER in message
    assert TOOL_NOT_AVAILABLE_SENTINEL in message, "the loop's capability-not-found count reads it"


def test_a_near_name_is_still_suggested() -> None:
    message = _unknown_refusal("list_ctem_cases_placeholder")
    assert UNKNOWN_TOOL_MARKER in message and "Did you mean: list_ctem_cases" in message


def test_a_registered_but_not_offered_tool_is_not_marked() -> None:
    # A real integration, MCP or custom tool the scoped executor refuses (deny-listed or
    # gated) stays in its inner registry: it is no invented name.
    name = "search_notion"
    message = _format_tool_not_found(
        f"Tool '{name}' {TOOL_NOT_AVAILABLE_SENTINEL}", name, NAMES, registered=[*NAMES, name]
    )
    assert UNKNOWN_TOOL_MARKER not in message
    assert TOOL_NOT_AVAILABLE_SENTINEL in message


def test_a_name_absent_from_the_registry_is_marked() -> None:
    name = "foo_placeholder"
    message = _format_tool_not_found(f"Tool '{name}' {TOOL_NOT_AVAILABLE_SENTINEL}", name, NAMES, registered=NAMES)
    assert UNKNOWN_TOOL_MARKER in message


def test_a_registered_but_not_offered_tool_error_may_be_accepted(store: Any) -> None:  # noqa: F811
    name = "search_notion"
    evidence = _format_tool_not_found(
        f"Tool '{name}' {TOOL_NOT_AVAILABLE_SENTINEL}", name, NAMES, registered=[*NAMES, name]
    )
    done = _dispose(_record(evidence), "platform_acceptable", "accepted")
    assert done["disposition"]["kind"] == "accepted"


def test_a_withheld_real_tool_is_not_marked() -> None:
    assert UNKNOWN_TOOL_MARKER not in describe_withheld("list_ctem_cases", "the run is read-only")


@pytest.mark.parametrize(
    ("friction_class", "disposition", "ref"),
    [
        ("platform_acceptable", "accepted", ""),
        ("knowledge", "accepted", ""),
        ("procedure", "accepted", ""),
        ("knowledge", "skill_edit", "skill X section 3"),
    ],
)
def test_an_unknown_tool_error_cannot_be_accepted(
    store: Any,  # noqa: F811
    friction_class: str,
    disposition: str,
    ref: str,
) -> None:
    friction = _record(_unknown_refusal())
    with pytest.raises(ValueError, match="no tool has"):
        _dispose(friction, friction_class, disposition, ref)
    assert store.rows[0].disposition_kind is None


def test_an_unknown_tool_error_is_disposed_procedure_with_a_ref(store: Any) -> None:  # noqa: F811
    friction = _record(_unknown_refusal())
    done = _dispose(friction, "procedure", "skill_edit", "CTEM loop skill section 2: list_ctem_cases")
    assert done["class"] == "procedure" and done["disposition"]["kind"] == "skill_edit"


def test_a_withheld_tool_error_may_still_be_accepted(store: Any) -> None:  # noqa: F811
    friction = _record(describe_withheld("list_ctem_cases", "the run is read-only"))
    done = _dispose(friction, "platform_acceptable", "accepted")
    assert done["disposition"]["kind"] == "accepted"
