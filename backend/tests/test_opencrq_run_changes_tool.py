"""Contract tests of get_opencrq_crq_run_changes (OpenCRQ's run-to-run change explanation).

``_trpc`` is patched; the procedures and the exact inputs are pinned against
``back/src/features/app-router/ale-change-explain/ale-change-explain-router.ts`` of the OpenCRQ
repository (``ComparedRunsInput`` plus ``timeZone`` for getRunChanges, plus the group window,
search, sort and page for getRunChangeGroup). The answers follow its output schemas
(``RunChangesSchema``, ``ChangeGroupRowSchema``).
"""

from __future__ import annotations

import contextlib
import copy
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from app.api.v1.mcp_platform import OPENCRQ_MCP_READ_TOOLS, OPENCRQ_MCP_TOOLS
from app.integrations.providers.opencrq import _common as opencrq_common
from app.integrations.providers.opencrq import build_tools, crq
from app.services.tool_classification import classify_tool_name
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.opencrq.io||test-token"
TENANT = "89c70e9a-8317-4da7-8765-1b9ba004c32c"
SCENARIO = "019edb28-0011-7000-8000-000000000001"
OLDEST = "01a2354a-0000-7000-8000-000000000001"
EARLIER = "01a2354a-1b32-785e-a056-aadfb714de91"
LATEST = "01a2354a-d5bd-78af-a8f5-a581c06816b2"
TOOL = "get_opencrq_crq_run_changes"

HISTORY = [
    {"id": LATEST, "createdAt": "2026-12-01T10:00:00.000Z"},
    {"id": OLDEST, "createdAt": "2026-11-30T10:00:00.000Z"},
    {"id": EARLIER, "createdAt": "2026-12-01T09:00:00.000Z"},
]


def _run(run_id: str, at: str) -> dict[str, Any]:
    return {"id": run_id, "createdAt": at, "readAt": at}


def _balance_only() -> dict[str, Any]:
    """No input change listed and no flag: only a figure the engine computed differs."""
    return {
        "before": _run(EARLIER, "2026-12-01T09:00:00.000Z"),
        "after": _run(LATEST, "2026-12-01T10:00:00.000Z"),
        "runs": [_run(EARLIER, "2026-12-01T09:00:00.000Z"), _run(LATEST, "2026-12-01T10:00:00.000Z")],
        "categories": [{"key": "run-results", "tabs": ["susceptibility"]}],
        "events": [
            {
                "category": "run-results",
                "moment": {"kind": "balance"},
                "direction": "down",
                "item": {"kind": "run-figure", "key": "susceptibility", "label": None, "link": None},
                "sentence": {"key": "value-changed", "parts": {}},
                "values": {"format": "share", "before": 0.189, "after": 0.185},
            }
        ],
    }


def _with_input_change() -> dict[str, Any]:
    changes = _balance_only()
    changes["events"] = [
        {
            "category": "controls",
            "moment": {"kind": "recorded", "at": "2026-12-01T09:30:00.000Z"},
            "direction": "down",
            "item": {
                "kind": "control",
                "key": "d9d1969b-3111-50f8-8a4e-b491f2a7ec3b/coverage",
                "label": "EDR Endpoint Detection and Response",
                "link": {"kind": "control", "controlId": "d9d1969b-3111-50f8-8a4e-b491f2a7ec3b"},
            },
            "sentence": {
                "key": "coverage-changed",
                "parts": {"control": "EDR Endpoint Detection and Response", "from": "L1", "to": "L2"},
            },
            "values": None,
        },
        {
            "category": "findings-critical",
            "moment": {"kind": "run", "runId": LATEST},
            "direction": "up",
            "item": {"kind": "cve-group", "key": "appeared", "label": None, "link": None},
            "sentence": {"key": "cve-group", "parts": {"count": 3}},
            "values": None,
            "group": {
                "kind": "appeared",
                "from": "2026-12-01T09:10:00.000Z",
                "to": "2026-12-01T09:50:00.000Z",
                "up": 3,
                "down": 0,
                "bands": [{"from": None, "to": "critical", "count": 3}],
            },
        },
    ]
    return changes


def _model_setting(key: str, fmt: str, before: Any, after: Any) -> dict[str, Any]:
    """A model setting: an input of the run, which OpenCRQ also gives a ``balance`` moment."""
    return {
        "category": "model",
        "moment": {"kind": "balance"},
        "direction": "none",
        "item": {"kind": "model-setting", "key": key, "label": None, "link": {"kind": "scenario-tab", "tab": "crq"}},
        "sentence": {"key": "value-changed", "parts": {}},
        "values": {"format": fmt, "before": before, "after": after},
    }


def _unattributed() -> dict[str, Any]:
    """The ALE moves and nothing listed explains it: OpenCRQ also hangs the computed figures on the later run."""
    changes = _balance_only()
    changes["events"][0]["moment"] = {"kind": "run", "runId": LATEST}
    changes["events"].append(
        {
            "category": "run-results",
            "moment": {"kind": "run", "runId": LATEST},
            "direction": "up",
            "item": {"kind": "run-figure", "key": "ale", "label": None, "link": {"kind": "scenario-tab", "tab": "crq"}},
            "sentence": {"key": "unattributed-change", "parts": {}},
            "values": {"format": "currency", "before": 1000.0, "after": 1500.0},
        }
    )
    return changes


def _small_share_move() -> dict[str, Any]:
    return {
        "category": "attacker-mixture",
        "moment": {"kind": "run", "runId": LATEST},
        "direction": "up",
        "item": {
            "kind": "actor-class-share",
            "key": "cybercrime",
            "label": None,
            "link": {"kind": "scenario-tab", "tab": "threat"},
        },
        "sentence": {"key": "value-changed", "parts": {}},
        "values": {"format": "share", "before": 0.40, "after": 0.404},
    }


def _line(out: str, item: str) -> str:
    """The one event line of an item."""
    (line,) = [text for text in out.splitlines() if text.startswith("- [") and item in text]
    return line


async def _explained(changes: dict[str, Any]) -> tuple[str, str]:
    """The answer, and its header: what stands outside the quarantined events."""
    with _recorded_trpc({"aleChangeExplain.getRunChanges": changes}):
        out = await _call(risk_scenario_id=SCENARIO, first_run_id=EARLIER, second_run_id=LATEST)
    return out, out.split("\nEvents (")[0]


GROUP_PAGE = {
    "rows": [
        {
            "item": {"kind": "cve", "key": "CVE-2026-1234", "label": "CVE-2026-1234", "link": None},
            "from": None,
            "to": "critical",
            "assets": 4,
            "at": "2026-12-01T09:10:00.000Z",
            "direction": "up",
        }
    ],
    "total": 3,
}


@contextlib.contextmanager
def _recorded_trpc(answers: dict[str, Any]) -> Iterator[list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    async def fake(
        base_url: str,
        headers: dict[str, str],
        procedure: str,
        action: str,
        *,
        input: Any = None,
        mutation: bool = False,
        tenant_id: str = "",
        client: Any = None,
    ) -> tuple[Any, None]:
        calls.append({"procedure": procedure, "input": input, "mutation": mutation, "tenant_id": tenant_id})
        return answers.get(procedure), None

    with patch.object(opencrq_common, "_trpc", fake), patch.object(crq, "_trpc", fake):
        yield calls


async def _call(**arguments: Any) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="call-1", name=TOOL, arguments={"tenant_id": TENANT, **arguments}))
    assert not result.is_error, result.content
    return result.content


def _compared(first: str, second: str) -> dict[str, Any]:
    return {"riskScenarioId": SCENARIO, "firstRunId": first, "secondRunId": second}


def test_the_tool_is_registered_as_a_read_and_exposed_over_mcp() -> None:
    executor = CallableToolExecutor()
    names = {t.name for t in build_tools(TOKEN, executor)}
    assert TOOL in names
    assert TOOL in executor._handlers
    assert TOOL in OPENCRQ_MCP_TOOLS
    assert TOOL in OPENCRQ_MCP_READ_TOOLS
    assert classify_tool_name(TOOL)[0] == "read"


async def test_by_default_the_latest_run_is_compared_with_the_one_before_it() -> None:
    answers = {
        "crqIndicators.getRunHistory": HISTORY,
        "aleChangeExplain.getRunChanges": _balance_only(),
    }
    with _recorded_trpc(answers) as calls:
        out = await _call(risk_scenario_id=SCENARIO)
    assert [c["procedure"] for c in calls] == [
        "crqIndicators.getRunHistory",
        "aleChangeExplain.getRunChanges",
    ]
    assert calls[1]["input"] == {**_compared(EARLIER, LATEST), "timeZone": "UTC"}
    assert calls[1]["mutation"] is False
    assert f"First run: {EARLIER}" in out
    assert f"Second run: {LATEST}" in out


async def test_computed_figures_alone_are_not_called_noise_nor_a_consequence() -> None:
    out, header = await _explained(_balance_only())
    assert "lists no input, model or estate change between these runs" in header
    assert "flags no unattributed ALE move" in header
    assert "could not attribute" not in out
    assert _line(out, "susceptibility").endswith(
        "lowers loss: run-figure susceptibility: 18.9% -> 18.5% (computed by the engine)"
    )
    assert "consequence" not in out
    assert "Monte Carlo" not in out


async def test_a_move_opencrq_cannot_attribute_is_said_in_the_header_and_on_the_ale_line() -> None:
    out, header = await _explained(_unattributed())
    assert "could not attribute the ALE move: no recorded input, model or estate change explains it" in header
    assert "It lists no such change between these runs" in header
    assert "not attributed" in _line(out, "run-figure ale")
    assert "not attributed" not in _line(out, "run-figure susceptibility")
    assert "Monte Carlo" not in out


async def test_an_unattributed_move_beside_small_share_moves_does_not_say_no_change_was_listed() -> None:
    changes = _unattributed()
    changes["events"].insert(0, _small_share_move())
    out, header = await _explained(changes)
    assert "no recorded input, model or estate change explains it" in header
    assert "The changes listed below do not account for it" in header
    assert "lists no" not in header
    assert "not attributed" in _line(out, "run-figure ale")
    assert "not attributed" not in _line(out, "cybercrime")


async def test_figures_beside_an_input_change_are_its_consequences() -> None:
    changes = _with_input_change()
    changes["events"] += _balance_only()["events"]
    out, header = await _explained(changes)
    assert _line(out, "susceptibility").endswith("(computed by the engine, a consequence of the changes listed)")
    assert "attribute" not in out
    assert "lists no" not in header
    assert "Monte Carlo" not in out


@pytest.mark.parametrize(
    ("key", "fmt", "before", "after", "shown"),
    [
        ("iterations", "count", 10000, 50000, "10,000 -> 50,000"),
        ("calibration-vintage", "text", "2026-09", "2026-12", "2026-09 -> 2026-12"),
    ],
)
async def test_a_changed_model_setting_is_a_change_not_a_computed_figure(
    key: str, fmt: str, before: Any, after: Any, shown: str
) -> None:
    changes = _balance_only()
    changes["events"].insert(0, _model_setting(key, fmt, before, after))
    out, header = await _explained(changes)
    assert "lists no" not in header
    assert _line(out, key).endswith(f"model-setting {key}: {shown} (changed between the two runs)")
    assert _line(out, "susceptibility").endswith("(computed by the engine, a consequence of the changes listed)")


async def test_no_event_means_opencrq_lists_no_difference() -> None:
    out, _ = await _explained({**_balance_only(), "events": []})
    assert "OpenCRQ lists no difference between these two runs" in out
    assert "Monte Carlo" not in out


async def test_an_unknown_sentence_key_changes_nothing() -> None:
    changes = _balance_only()
    expected, _ = await _explained(changes)
    changes["events"][0]["sentence"] = {"key": "some-later-key", "parts": {}}
    out, _ = await _explained(changes)
    assert _line(out, "susceptibility") == _line(expected, "susceptibility")
    assert "attributed" not in _line(out, "susceptibility")


def test_the_description_names_the_flag_and_no_monte_carlo_balance() -> None:
    (tool,) = [t for t in build_tools(TOKEN, CallableToolExecutor()) if t.name == TOOL]
    assert "could not attribute the ALE move" in tool.description
    assert "Monte Carlo" not in tool.description


async def test_explicit_runs_and_zone_are_sent_and_history_is_not_read() -> None:
    with _recorded_trpc({"aleChangeExplain.getRunChanges": _with_input_change()}) as calls:
        out = await _call(
            risk_scenario_id=SCENARIO,
            first_run_id=EARLIER,
            second_run_id=LATEST,
            time_zone="Europe/Paris",
        )
    assert calls == [
        {
            "procedure": "aleChangeExplain.getRunChanges",
            "input": {**_compared(EARLIER, LATEST), "timeZone": "Europe/Paris"},
            "mutation": False,
            "tenant_id": TENANT,
        }
    ]
    assert "lists no input, model or estate change" not in out
    assert "control EDR Endpoint Detection and Response (d9d1969b-3111-50f8-8a4e-b491f2a7ec3b/coverage)" in out
    assert "recorded at 2026-12-01T09:30:00.000Z" in out
    assert "group appeared: 3 raise loss, 0 lower it" in out
    assert "no band -> critical: 3" in out
    assert "page one with group_category and group_kind" in out
    # Item labels come from OpenCRQ users and feeds: they sit in a quarantine block.
    assert "OpenCRQ CRQ run changes (item labels)" in out


async def test_a_group_is_paged_with_the_window_the_comparison_names() -> None:
    answers = {
        "aleChangeExplain.getRunChanges": _with_input_change(),
        "aleChangeExplain.getRunChangeGroup": GROUP_PAGE,
    }
    with _recorded_trpc(answers) as calls:
        out = await _call(
            risk_scenario_id=SCENARIO,
            first_run_id=EARLIER,
            second_run_id=LATEST,
            group_category="findings-critical",
            group_kind="appeared",
            limit=1,
        )
    assert calls[1] == {
        "procedure": "aleChangeExplain.getRunChangeGroup",
        "input": {
            **_compared(EARLIER, LATEST),
            "category": "findings-critical",
            "kind": "appeared",
            "from": "2026-12-01T09:10:00.000Z",
            "to": "2026-12-01T09:50:00.000Z",
            "search": "",
            "sort": None,
            "offset": 0,
            "limit": 1,
        },
        "mutation": False,
        "tenant_id": TENANT,
    }
    assert "cve CVE-2026-1234: band none -> critical, 4 asset(s)" in out
    assert "Showing 1-1 of 3; call again with offset=1" in out


def _with_two_matching_groups() -> dict[str, Any]:
    changes = _with_input_change()
    later = copy.deepcopy(changes["events"][1])
    later["group"].update({"from": "2026-12-02T08:00:00.000Z", "to": "2026-12-02T08:40:00.000Z", "up": 2})
    changes["events"].append(later)
    return changes


async def test_several_groups_of_one_category_and_kind_are_listed_then_selected_by_window() -> None:
    answers = {
        "aleChangeExplain.getRunChanges": _with_two_matching_groups(),
        "aleChangeExplain.getRunChangeGroup": GROUP_PAGE,
    }
    group = {"group_category": "findings-critical", "group_kind": "appeared"}
    with _recorded_trpc(answers) as calls:
        listed = await _call(risk_scenario_id=SCENARIO, first_run_id=EARLIER, second_run_id=LATEST, **group)
    assert [c["procedure"] for c in calls] == ["aleChangeExplain.getRunChanges"]
    assert "2 appeared groups in category findings-critical" in listed
    assert "group_from=2026-12-01T09:10:00.000Z (to 2026-12-01T09:50:00.000Z)" in listed
    assert "group_from=2026-12-02T08:00:00.000Z (to 2026-12-02T08:40:00.000Z)" in listed

    with _recorded_trpc(answers) as calls:
        await _call(
            risk_scenario_id=SCENARIO,
            first_run_id=EARLIER,
            second_run_id=LATEST,
            group_from="2026-12-02T08:00:00.000Z",
            **group,
        )
    assert calls[1]["input"]["from"] == "2026-12-02T08:00:00.000Z"
    assert calls[1]["input"]["to"] == "2026-12-02T08:40:00.000Z"

    with _recorded_trpc(answers) as calls:
        missing = await _call(
            risk_scenario_id=SCENARIO,
            first_run_id=EARLIER,
            second_run_id=LATEST,
            group_from="2026-11-30T00:00:00.000Z",
            **group,
        )
    assert [c["procedure"] for c in calls] == ["aleChangeExplain.getRunChanges"]
    assert "No appeared group from 2026-11-30T00:00:00.000Z in category findings-critical" in missing


async def test_a_group_the_comparison_does_not_hold_is_said_and_not_requested() -> None:
    with _recorded_trpc({"aleChangeExplain.getRunChanges": _balance_only()}) as calls:
        out = await _call(
            risk_scenario_id=SCENARIO,
            first_run_id=EARLIER,
            second_run_id=LATEST,
            group_category="assets-high",
            group_kind="posture-moved",
        )
    assert [c["procedure"] for c in calls] == ["aleChangeExplain.getRunChanges"]
    assert "No posture-moved group in category assets-high" in out


async def test_the_first_run_of_a_scenario_has_nothing_to_compare_with() -> None:
    with _recorded_trpc({"crqIndicators.getRunHistory": HISTORY}) as calls:
        out = await _call(risk_scenario_id=SCENARIO, second_run_id=OLDEST)
    assert [c["procedure"] for c in calls] == ["crqIndicators.getRunHistory"]
    assert "is the first run of this risk scenario" in out


async def test_runs_opencrq_does_not_compare_are_said_so() -> None:
    with _recorded_trpc({"aleChangeExplain.getRunChanges": None}):
        out = await _call(risk_scenario_id=SCENARIO, first_run_id=EARLIER, second_run_id=LATEST)
    assert "OpenCRQ compares no such runs" in out


@pytest.mark.parametrize(
    ("arguments", "refusal"),
    [
        ({"group_category": "controls"}, "group_category and group_kind go together"),
        ({"group_from": "2026-12-01T09:10:00.000Z"}, "group_from selects among the groups"),
        ({"group_category": "nope", "group_kind": "left"}, "group_category must be one of"),
        ({"time_zone": "+01:00"}, "time_zone must be an IANA zone name"),
    ],
)
async def test_a_call_opencrq_would_refuse_is_refused_before_any_call(arguments: dict[str, Any], refusal: str) -> None:
    with _recorded_trpc({}) as calls:
        out = await _call(risk_scenario_id=SCENARIO, **arguments)
    assert calls == []
    assert refusal in out
