"""The OpenCRQ tools say when a figure was computed, and when it is older than the current ALE (#7146).

OpenCRQ keeps figures of one risk scenario that different runs computed: an automatic price pass moves
the ALE and leaves the control what-ifs and the plan figures of an older run in place. The tools show
the date OpenCRQ gives; they never refuse nor recompute.
"""

from __future__ import annotations

import contextlib
import copy
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app.core.procedure_manifest import Manifest, parse_manifest
from app.integrations.providers.opencrq import _common as opencrq_common
from app.integrations.providers.opencrq import build_tools
from app.integrations.providers.opencrq import crq as opencrq_crq
from app.integrations.providers.opencrq import dashboard as opencrq_dashboard
from app.integrations.providers.opencrq import treatment as opencrq_treatment
from app.integrations.providers.opencrq.procedure_manifest import HiddenTool, availability, load_tool_procedures
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.opencrq.io||test-token"
DATA = Path(__file__).parent / "data" / "opencrq"
WHAT_IF = "get_opencrq_crq_what_if"
WHAT_IFS = "crqIndicators.getWhatIfResults"
DATES = "crqIndicators.getFigureFamilyDates"
RECOMPUTE = 'run_opencrq_crq_simulation(risk_scenario_id, family="levers")'
LARGEST_ROW = "control d9d1969b-3111-50f8-8a4e-b491f2a7ec3b (coverage upgrade)"


def _data(procedure: str) -> Any:
    return copy.deepcopy(json.loads((DATA / f"{procedure}.json").read_text(encoding="utf-8"))["data"])


async def _run(tool: str, answers: dict[str, Any], **arguments: Any) -> tuple[str, list[str]]:
    """The tool's answer and the procedures it sent; an ``Exception`` in *answers* is that call's error."""
    sent: list[str] = []

    async def fake(base_url: str, headers: Any, procedure: str, action: str, **kwargs: Any) -> tuple[Any, str | None]:
        sent.append(procedure)
        answer = answers.get(procedure)
        return (None, str(answer)) if isinstance(answer, Exception) else (answer, None)

    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    with contextlib.ExitStack() as stack:
        for module in (opencrq_common, opencrq_crq, opencrq_dashboard, opencrq_treatment):
            stack.enter_context(patch.object(module, "_trpc", fake))
        result = await executor.execute_tool(ToolCall(id="1", name=tool, arguments={"tenant_id": "t-1", **arguments}))
    assert not result.is_error, result.content
    return result.content, sent


async def _what_if(dates: Any, **arguments: Any) -> tuple[str, list[str]]:
    answers = {WHAT_IFS: _data(WHAT_IFS), DATES: dates}
    return await _run(WHAT_IF, answers, risk_scenario_id="s-1", **arguments)


# --- The control what-ifs ---------------------------------------------------------------


async def test_what_ifs_older_than_the_ale_show_both_dates_and_the_recompute_call() -> None:
    out, sent = await _what_if(_data(DATES))
    line = next(row for row in out.splitlines() if "2026-10-14 10:13 UTC" in row)
    assert "before the current ALE of 2026-10-14 13:52 UTC" in line
    assert "some or all rows may be out of date" in line
    assert RECOMPUTE in line
    # Above the rows, and the rows are all there.
    assert out.index(line) < out.index(LARGEST_ROW)
    assert "what-if results (2," in out
    # Nothing is recomputed on the agent's behalf.
    assert sent == [WHAT_IFS, DATES, "controlCapabilities.getControlCapabilities"]


async def test_what_ifs_of_the_current_run_show_their_date_and_no_warning() -> None:
    dates = _data(DATES)
    dates["levers"] = {"computedAt": dates["headlineAt"], "olderThanHeadline": False}
    out, _ = await _what_if(dates)
    assert "Computed on 2026-10-14 13:52 UTC, with the current ALE." in out
    assert "out of date" not in out and "run_opencrq_crq_simulation" not in out
    assert LARGEST_ROW in out


@pytest.mark.parametrize(
    "dates",
    [
        RuntimeError("Error: OpenCRQ get CRQ figure dates failed: no such procedure"),
        None,
        {"headlineAt": "2026-10-14T13:52:51.431Z", "levers": None, "techniques": None, "cves": None},
        {"headlineAt": "2026-10-14T13:52:51.431Z", "levers": {"computedAt": "soon", "olderThanHeadline": False}},
        ["not an object"],
    ],
    ids=["error", "no-run", "no-levers-date", "unreadable-date", "unexpected-shape"],
)
async def test_what_ifs_are_still_returned_when_their_date_cannot_be_read(dates: Any) -> None:
    out, _ = await _what_if(dates)
    assert LARGEST_ROW in out and "what-if results (2," in out
    line = next(row for row in out.splitlines() if "date" in row and "could not be read" in row)
    assert "may be older than the current ALE" in line
    assert "with the current ALE" not in out and "soon" not in out
    if isinstance(dates, Exception):
        assert "no such procedure" in line


async def test_a_what_if_page_and_a_control_filter_carry_the_date_too() -> None:
    page, _ = await _what_if(_data(DATES), offset=1, limit=1)
    filtered, _ = await _what_if(_data(DATES), control_id="4c5d8d76-763f-5b20-8b5c-fe80d72682eb")
    for out in (page, filtered):
        assert LARGEST_ROW not in out
        assert "2026-10-14 10:13 UTC" in out and "before the current ALE" in out


def test_the_what_if_description_mentions_the_date() -> None:
    tools = build_tools(TOKEN, CallableToolExecutor())
    description = next(t.description for t in tools if t.name == WHAT_IF)
    assert "date" in description and "older than the current ALE" in description


# --- An OpenCRQ that does not serve the date ----------------------------------------------


def _manifest_without(*missing: str) -> Manifest:
    paths = sorted({p for sent in load_tool_procedures().values() for p in sent} - set(missing))
    manifest = parse_manifest(
        {
            "formatVersion": 1,
            "fingerprint": "ab" * 32,
            "procedures": [{"path": path, "type": "query", "input": None} for path in paths],
        }
    )
    assert manifest is not None
    return manifest


def test_an_opencrq_without_the_date_read_keeps_the_what_if_tool() -> None:
    assert DATES in load_tool_procedures()[WHAT_IF]
    older = _manifest_without(DATES)
    assert availability(older, load_tool_procedures()) == {}
    names = {tool.name for tool in build_tools(TOKEN, CallableToolExecutor(), opencrq_manifest=older)}
    assert WHAT_IF in names


def test_an_opencrq_without_the_what_ifs_still_hides_the_tool_and_names_only_them() -> None:
    hidden = availability(_manifest_without(DATES, WHAT_IFS), load_tool_procedures())
    assert hidden == {WHAT_IF: HiddenTool((WHAT_IFS,))}


# --- The treatment plan -------------------------------------------------------------------


async def _plan(projection: dict[str, Any]) -> list[str]:
    plan = _data("treatmentPlans.getTreatmentPlan")
    answers = {
        "treatmentPlans.getTreatmentPlan": plan,
        "treatmentPlans.getTreatmentPlanProjection": projection,
        "treatmentPlans.getTreatmentPlanCandidates": [],
    }
    out, _ = await _run("get_opencrq_treatment_plan", answers, treatment_plan_id=plan["id"])
    return out.splitlines()


async def test_a_plan_scenario_priced_on_an_older_run_shows_its_date_and_the_mark() -> None:
    lines = await _plan(_data("treatmentPlans.getTreatmentPlanProjection"))
    priced = next(row for row in lines if "Business Interruption on Internet Banking Platform" in row)
    assert "ALE 129,337 USD/yr to 120,286 USD/yr" in priced
    assert "2026-10-14 10:13 UTC" in priced and "older than the current ALE" in priced
    unpriced = next(row for row in lines if "Data Breach on AML/KYC Screening Platform" in row)
    assert unpriced.endswith("not priced (incomplete)")


async def test_a_plan_scenario_priced_on_the_current_run_shows_its_date_and_no_mark() -> None:
    projection = _data("treatmentPlans.getTreatmentPlanProjection")
    projection["scenarios"][1]["olderThanHeadline"] = False
    priced = next(row for row in await _plan(projection) if "Business Interruption" in row)
    assert "2026-10-14 10:13 UTC" in priced and "older than" not in priced


async def test_a_plan_of_an_opencrq_without_the_run_date_reads_as_before() -> None:
    projection = _data("treatmentPlans.getTreatmentPlanProjection")
    for scenario in projection["scenarios"]:
        del scenario["runCreatedAt"], scenario["olderThanHeadline"]
    priced = next(row for row in await _plan(projection) if "Business Interruption" in row)
    assert priced.endswith("reduction 9,051 USD/yr (P10 7,381 USD, P90 13,669 USD)")


# --- The risk dashboard -------------------------------------------------------------------


async def test_the_dashboard_says_its_control_reductions_are_undated_and_names_the_tool() -> None:
    out, _ = await _run(
        "get_opencrq_risk_dashboard",
        {
            "dashboard.getScenarioSummaries": _data("dashboard.getScenarioSummaries"),
            "dashboard.getTopControls": _data("dashboard.getTopControls"),
        },
    )
    [line] = [row for row in out.splitlines() if WHAT_IF in row]
    assert "stored what-ifs" in line and "date is not given here" in line


async def test_a_dashboard_without_control_reductions_says_nothing_of_their_date() -> None:
    out, _ = await _run("get_opencrq_risk_dashboard", {"dashboard.getTopControls": []})
    assert WHAT_IF not in out
