# SPDX-License-Identifier: Apache-2.0

"""#6590: a validation says which launched steps failed to run, never "no template" for one of them.

- A step that ended in ERROR is "not executed" with its status, whether or not it has a technique, and it
  is kept on the case with its inject id and title. With none, a passing result is not conclusive.
- "not tested (no template)" is said only of an id with no step; when the platform does not know whether a
  step existed, it says "not tested" with no reason.
- The played count and the non-conclusive rule of #5720 hold for the steps that have a technique.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.cases import case_publish, validation_record
from app.services.ctem.scoping import case_history, pending_events
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.ctem.validation import validation_window as window_mod
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

_SCENARIO_ID = "5a2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b6590"
_NOW = datetime(2026, 12, 24, 13, 0, tzinfo=UTC)
_SIM = "sim-6590"
_CVE = "CVE-2024-3400"
_NO_TEMPLATE = "not tested (no template)"

#: One launched step: ``(inject id, techniques, status, title)``.
Step = tuple[str, list[str], str, str]

_A: Step = ("inj-A", ["T1005"], "SUCCESS", "Collect local files")
_B: Step = ("inj-B", ["T1113"], "ERROR", "Capture the screen")
_C: Step = ("inj-C", [], "ERROR", f"Check {_CVE} on the gateway")


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _scenario(total: int, missing: list[str] | None = None) -> Any:
    db = _Db()
    playable = total - len(missing or [])
    raw = {"scenario_id": _SCENARIO_ID, "techniques_total": total, "techniques_playable": playable}
    scenario_mod.record_scenario(
        cast(Any, db),
        SimpleNamespace(id=uuid.uuid4()),
        {**raw, **({"missing_techniques": missing} if missing else {})},
        actor="agent",
    )
    (row,) = db.added
    row.at = _NOW - timedelta(hours=1)
    return row


def _window(steps: list[Step], *, plan: list[str] | None = None) -> Any:
    ran = sorted({t for _, techniques, _, _ in steps for t in techniques})
    evidence = {
        "simulation_id": _SIM,
        "scenario_id": _SCENARIO_ID,
        # As stored since #5432: no title, so the windows already on the cases keep working.
        "injects": [{"id": i, "techniques": techniques} for i, techniques, _, _ in steps],
        "techniques": ran,
        "plan_techniques": plan or ran,
    }
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind=window_mod.HISTORY_KIND,
        at=_NOW,
        issue=f"openaev:{_SIM}",
        evidence=json.dumps(evidence),
    )


def _executions(steps: list[Step]) -> dict[str, dict[str, Any]]:
    return {
        i.lower(): window_mod.execution_of(
            {"inject_id": i, "inject_status": {"status_name": status}, **({"inject_title": title} if title else {})}
        )
        for i, _, status, title in steps
    }


def _events(steps: list[Step], *, total: int | None = None, missing: list[str] | None = None) -> list[Any]:
    figures = total if total is not None else len({t for s in steps for t in s[1]}) + len(missing or [])
    return [_scenario(figures, missing), _window(steps)]


def _parts(steps: list[Step], ids: list[str], **kwargs: Any) -> dict[str, list[str]]:
    events = kwargs.pop("events", None) or _events(steps)
    kwargs.setdefault("executions", _executions(steps))
    return dict(scenario_mod.coverage_parts(events, kwargs.pop("ref", _SIM), ids, **kwargs))


async def _no_publish(_pending: pending_events.PendingEvents) -> None:
    return None


@pytest.fixture
def record(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    """Record a validation of a launch through the tool: ``(stored entry, answer)``."""

    async def _run(
        steps: list[Step],
        *,
        events: list[Any] | None = None,
        read: tuple[Any, bool] | None = None,
        **args: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        async def _history(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
            return {i: _events(steps) if events is None else events for i in ids}

        async def _read(_db: Any, _user: str, _simulation: str | None) -> tuple[Any, bool]:
            return (_executions(steps), False) if read is None else read

        monkeypatch.setattr(case_history, "events_of", _history)
        monkeypatch.setattr(window_mod, "executions_at_record", _read)
        monkeypatch.setattr(case_publish, "publish_pending", _no_publish)
        given = {"provider": "openaev", "ref": _SIM, "result": "failed", "note": "Verdict.", **args}
        answer = await env.call("record_ctem_case_validation", case_id=str(env.case.id), **given)
        return env.case.validations[-1], json.loads(answer)

    return _run


# -- the issue's acceptance tests --------------------------------------------------------------------


async def test_the_reproduction_names_the_failed_steps_and_only_d_has_no_template(record: Any) -> None:
    steps = [_A, _B, _C]
    entry, answer = await record(steps, events=_events(steps, missing=["T1560"]), not_tested=["T1113", _CVE, "T1560"])
    lines = entry["note"].splitlines()
    assert f"- not executed: T1113 (ERROR), {_CVE} (ERROR)." in lines
    assert f"- {_NO_TEMPLATE}: T1560." in lines
    rows = [
        {"technique": "T1113", "status": "ERROR", "inject_id": "inj-B", "title": "Capture the screen"},
        {"status": "ERROR", "inject_id": "inj-C", "title": f"Check {_CVE} on the gateway"},
    ]
    assert entry["partial_scenario"]["not_executed"] == rows
    assert answer["partial_scenario"]["not_executed"] == rows
    # #5720: the count is unchanged.
    assert (entry["partial_scenario"]["played"], entry["partial_scenario"]["total"]) == (1, 3)


async def test_a_failed_step_mapped_to_another_technique_is_identified_by_its_row(record: Any) -> None:
    step: Step = ("inj-X", ["T1560", "T1560.001"], "ERROR", "[T1083] Drop the cab file")
    entry, _ = await record([_A, step], not_tested=["T1083"])
    for row in entry["partial_scenario"]["not_executed"]:
        assert row["inject_id"] == "inj-X" and row["title"] == "[T1083] Drop the cab file"
    assert "T1083 (ERROR)" in entry["note"] and "no template" not in entry["note"]


async def test_ids_with_no_step_keep_the_label(record: Any) -> None:
    entry, _ = await record([_A], not_tested=["T1560", _CVE])
    assert f"- {_NO_TEMPLATE}: T1560, {_CVE}." in entry["note"].splitlines()
    assert "partial_scenario" not in entry


async def test_unread_statuses_give_no_reason(record: Any) -> None:
    entry, _ = await record([_A, _B], read=(None, True), not_tested=["T1113", "T1560"])
    assert "- not tested: T1113, T1560." in entry["note"].splitlines()
    assert "no template" not in entry["note"] and "not executed" not in entry["note"]


# -- the points the issue missed ---------------------------------------------------------------------


@pytest.mark.parametrize("others", [[_A, ("inj-D", ["T1113"], "SUCCESS", "")], []])
async def test_a_failed_step_with_no_technique_is_reported_and_the_pass_is_not_conclusive(
    record: Any,
    env: SimpleNamespace,  # noqa: F811
    others: list[Step],
) -> None:
    state = env.case.state
    entry, answer = await record([*others, _C], result="passed")
    assert entry["conclusive"] is False and entry["result"] == "inconclusive"
    assert env.case.state == state
    [row] = entry["partial_scenario"]["not_executed"]
    assert row == {"status": "ERROR", "inject_id": "inj-C", "title": f"Check {_CVE} on the gateway"}
    assert answer["partial_scenario"]["not_executed"] == [row]
    assert f"not executed: Check {_CVE} on the gateway (ERROR)" in entry["note"]
    assert entry["partial_scenario"]["not_tested"] == []
    assert entry["partial_scenario"]["played"] == entry["partial_scenario"]["total"] == len(others)


async def test_a_failed_step_is_reported_on_a_case_with_no_scenario_figures(record: Any) -> None:
    entry, _ = await record([_C], events=[_window([_C])], result="passed")
    assert entry["conclusive"] is False
    assert entry["partial_scenario"]["not_executed"][0]["inject_id"] == "inj-C"


async def test_every_step_executed_leaves_the_pass_as_it_is(record: Any) -> None:
    done: Step = ("inj-C", [], "SUCCESS", f"Check {_CVE}")
    entry, answer = await record([_A, done], result="passed", conclusive=True)
    assert "partial_scenario" not in entry and "partial_scenario" not in answer
    assert entry["note"] == "Verdict." and entry["result"] == "passed"


def test_the_store_keeps_the_named_rows_and_drops_the_unnamed_ones() -> None:
    kept = validation_record._not_executed_row(
        {"technique": "bogus", "status": "error", "inject_id": "inj-C", "title": "a\n b"}
    )
    assert kept == {"status": "ERROR", "inject_id": "inj-C", "title": "a b"}
    mapped = validation_record._not_executed_row({"technique": "t1113", "status": "ERROR"})
    assert mapped == {"technique": "T1113", "status": "ERROR"}
    assert validation_record._not_executed_row({"status": "ERROR"}) is None
    assert validation_record._not_executed_row("T1113") is None


async def test_a_listed_inject_with_no_technique_matched_the_launch(record: Any) -> None:
    entry, answer = await record([_A, _C], not_tested=["INJ-C"])
    assert "matched no inject" not in entry["note"] and "not_tested_dropped" not in answer
    assert "(ERROR)" in entry["note"]
    entry, answer = await record([_A, _C], not_tested=["inj-C", "not-an-id"])
    assert answer["not_tested_dropped"] == 1
    assert "1 listed id(s) matched no inject of the launch" in entry["note"]


async def test_a_listed_inject_that_ran_keeps_a_pass_not_conclusive(record: Any) -> None:
    done: Step = ("inj-C", [], "SUCCESS", "Gateway check")
    entry, _ = await record([_A, done], result="passed", not_tested=["inj-C"])
    assert entry["conclusive"] is False
    assert "- not tested: Gateway check." in entry["note"].splitlines()


def test_a_cve_is_tied_to_a_step_only_on_an_explicit_match() -> None:
    unnamed: Step = ("inj-C", [], "ERROR", "Nuclei scan")
    # A failed step that names no CVE may be the one listed, or not: no reason is given.
    assert _parts([_A, unnamed], [_CVE]) == {"not executed": ["Nuclei scan (ERROR)"], "not tested": [_CVE]}
    # The same step with no title: its inject id names it.
    untitled: Step = ("inj-C", [], "ERROR", "")
    assert _parts([_A, untitled], [_CVE]) == {"not executed": ["inj-C (ERROR)"], "not tested": [_CVE]}
    # A longer id is another CVE.
    other: Step = ("inj-C", ["T1190"], "ERROR", f"Check {_CVE}1")
    assert _parts([_A, other], [_CVE]) == {"not executed": ["T1190 (ERROR)"], _NO_TEMPLATE: [_CVE]}


def test_the_contract_label_names_the_cve() -> None:
    labels = {"en": f"Nuclei {_CVE.lower()}"}
    contract = {"injector_contract_labels": labels, "injector_contract_content": "CVE-2020-0001"}
    row = {"inject_title": "Gateway", "inject_injector_contract": contract, "inject_status": {"status_name": "ERROR"}}
    assert window_mod.execution_of(row) == {"status": "ERROR", "played": False, "title": "Gateway", "cves": [_CVE]}


def test_two_failed_steps_on_one_technique_are_two_rows() -> None:
    steps: list[Step] = [_A, _B, ("inj-E", ["T1113"], "TIMEOUT", "")]
    partial = scenario_mod.partial_validation(_events(steps), _SIM, executions=_executions(steps))
    assert partial is not None
    assert [(r["technique"], r["status"], r["inject_id"]) for r in partial["not_executed"]] == [
        ("T1113", "ERROR", "inj-B"),
        ("T1113", "TIMEOUT", "inj-E"),
    ]
    assert partial["ids"] == ["T1113"] and (partial["played"], partial["total"]) == (1, 2)


async def test_a_technique_one_step_ran_and_another_failed_stays_played(record: Any) -> None:
    again: Step = ("inj-E", ["T1005"], "ERROR", "Collect again")
    order = ["inj-A", "T1005", "inj-E"]
    entry, _ = await record([_A, again], result="passed", conclusive=True, run_order=order)
    partial = entry["partial_scenario"]
    assert (partial["played"], partial["total"], partial["not_tested"]) == (1, 1, [])
    assert partial["not_executed"] == [
        {
            "technique": "T1005",
            "status": "ERROR",
            "inject_id": "inj-E",
            "title": "Collect again",
            "technique_played": True,
        }
    ]
    assert entry["result"] == "passed" and entry["conclusive"] is True
    # The technique that ran stays in the run order; only the failed step leaves it.
    assert entry["run_order"] == ["inj-A", "T1005"]
    assert "- not executed: T1005 step Collect again (ERROR)." in entry["note"].splitlines()


def test_the_readers_take_a_row_with_no_technique() -> None:
    steps = [_A, _B, _C]
    partial = scenario_mod.partial_validation(_events(steps), _SIM, executions=_executions(steps))
    assert partial is not None
    assert partial["ids"] == ["T1113"] and (partial["played"], partial["total"]) == (1, 2)
    assert "1 of 2 techniques played" in partial["note"]
    assert f"not executed: T1113 (ERROR), Check {_CVE} on the gateway (ERROR)" in partial["note"]
    assert scenario_mod.played_run_order(["inj-A", "inj-C", "T1113", "x"], partial) == ["inj-A", "x"]


# -- "no reason" when the platform does not know ------------------------------------------------------


def test_no_reason_without_a_known_launch() -> None:
    assert _parts([_A], ["T1560"], ref="another-run") == {"not tested": ["T1560"]}
    legacy = SimpleNamespace(
        kind=window_mod.HISTORY_KIND, at=_NOW, issue=f"openaev:{_SIM}", evidence=json.dumps({"simulation_id": _SIM})
    )
    assert _parts([_A], ["T1560"], events=[_scenario(1), legacy]) == {"not tested": ["T1560"]}
    assert _parts([_A], ["T1560"], executions=None) == {"not tested": ["T1560"]}


def test_statuses_of_other_injects_say_nothing_of_the_launch() -> None:
    # A window kept from the approval holds the scenario's inject ids, the simulation ran its own copies.
    copies = _executions([("copy-1", [], "SUCCESS", ""), ("copy-2", [], "ERROR", "")])
    events = _events([_A, _C])
    assert _parts([], ["T1005"], events=events, executions=copies) == {"not tested": ["T1005"]}
    partial = scenario_mod.partial_validation(events, _SIM, executions=copies)
    assert partial is not None and partial["played"] is None and partial["conclusive"] is False
    assert "NOT_STARTED" not in partial["note"]


def test_a_scenario_step_the_launch_left_out_has_a_template() -> None:
    events = [_scenario(3, ["T1560"]), _window([_A], plan=["T1005", "T1057", "T1560"])]
    assert _parts([_A], ["T1057", "T1560"], events=events) == {"not tested": ["T1057"], _NO_TEMPLATE: ["T1560"]}


async def test_a_provider_that_runs_no_scenario_keeps_its_label(record: Any) -> None:
    entry, _ = await record([_A], provider="nuclei", not_tested=[_CVE])
    assert f"- {_NO_TEMPLATE}: {_CVE}." in entry["note"].splitlines()


def test_the_schema_asks_for_the_ids_with_no_step(env: SimpleNamespace) -> None:  # noqa: F811
    tool = next(d for d in env.defs if d.name == "record_ctem_case_validation")
    assert tool.input_schema["properties"]["not_tested"]["description"] == "Ids with no step."
