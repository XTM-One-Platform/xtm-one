"""GROUP_SUB_SUITES is pinned against the builders (#5257).

``builtin_wiring_keys`` keeps a sub-suite only when a group's allow list names
one of its own functions, so a function a builder gains without a matching
entry in ``GROUP_SUB_SUITES`` would never be wired for a scoped agent. These
tests fail on that drift.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.services.builtin_tool_catalog import build_builtin_tool_member_catalog
from app.services.builtin_tool_wiring import (GROUP_SUB_SUITES,
                                              SUB_SUITE_GROUP,
                                              group_sub_suite_functions)

_Members = dict[str, list[dict[str, Any]]]

#: The trace builder serves both trace sub-suites: pinned as a group below.
_TRACE_SUB_SUITES = frozenset({"inspect_my_traces", "inspect_agent_traces"})

_SUB_SUITES = [(group, key) for group, subs in GROUP_SUB_SUITES.items() for key in subs if key not in _TRACE_SUB_SUITES]


@pytest.fixture(scope="module")
def members() -> _Members:
    return build_builtin_tool_member_catalog(include_disabled=True)


@pytest.mark.parametrize(("group", "key"), _SUB_SUITES, ids=[key for _group, key in _SUB_SUITES])
def test_sub_suite_functions_match_their_builder(members: _Members, group: str, key: str) -> None:
    assert key in members, f"{group}.{key} has no builder"
    assert GROUP_SUB_SUITES[group][key] == tuple(d["name"] for d in members[key])


def test_the_trace_sub_suites_cover_the_trace_builder(members: _Members) -> None:
    built = {d["name"] for d in members["observability"]}
    assert set(group_sub_suite_functions("observability")) == built


def test_every_sub_suite_key_belongs_to_one_group() -> None:
    keys = [key for subs in GROUP_SUB_SUITES.values() for key in subs]
    assert len(keys) == len(set(keys))
    assert set(SUB_SUITE_GROUP) == set(keys)
    assert not set(keys) & set(GROUP_SUB_SUITES)
