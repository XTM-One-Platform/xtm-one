# SPDX-License-Identifier: Apache-2.0
"""#6171, reopened: nothing recommends a collector repair the launch does not need.

Pinned without a database and without OpenAEV:
- an option that waits for a collector repair gets a write warning when a running collector answers every
  detection and prevention of its steps, whatever the verdict source; the recommendation stays the agent's;
- "covered" is not "running": the last run is read on the collectors these steps need, and an unread one proves
  nothing;
- a Logging expectation nothing answers marks no run unscored and calls for no repair, with the collector record
  as OpenAEV returns it (no declared types) and as it may return it later;
- the healthcheck answer names the cause and the last runs, stays short and never fails;
- the seeded texts carry one rule, scoped to the launch.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.integrations.providers.openaev import build_tools, simulations
from app.integrations.providers.openaev import expectation_coverage as cov
from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_healthcheck as healthcheck
from app.tools.base import CallableToolExecutor, ToolCall

_COLLECTOR = ["security_system_collector"]
_ERROR_ROW = {"type": "SECURITY_SYSTEM_COLLECTOR", "detail": "EMPTY", "status": "ERROR"}
_FRESH = timedelta(minutes=5)
_STALE = timedelta(days=2)


def _row(inject_id: str, title: str, *types: tuple[str, list[str]]) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": title,
        "inject_enabled": True,
        "inject_content": {
            "expectations": [
                {"expectation_type": t, "expectation_expected_security_platform_types": scope} for t, scope in types
            ]
        },
    }


_A = _row("a", "Endpoint step", ("DETECTION", ["EDR"]), ("PREVENTION", ["EDR"]))
_Z = _row("z", "Log step", ("DETECTION", ["EDR"]), ("LOGGING", []))
#: Detection on a registered SIEM whose collector answers only Logging: a real gap.
_GAP = _row("g", "SIEM step", ("DETECTION", ["SIEM"]))


def _platform(kind: str, *collectors: str) -> dict[str, Any]:
    return {"asset_id": f"p-{kind}", "security_platform_type": kind, "security_platform_collectors": list(collectors)}


def _collector(cid: str, age: timedelta | None, types: list[str] | None = None) -> dict[str, Any]:
    """A collector as ``GET /api/collectors`` returns it: no declared types unless *types* is given."""
    last = (datetime.now(UTC) - age).isoformat() if age is not None else None
    record = {"collector_id": cid, "collector_name": f"{cid} collector", "collector_last_execution": last}
    return record if types is None else {**record, "collector_supported_expectation_types": types}


def _edr(age: timedelta | None = _FRESH, types: list[str] | None = None) -> cov.TenantCoverage:
    return cov.tenant_coverage([_platform("EDR", "edr")], [_collector("edr", age, types)])


def _coverage(tenant: cov.TenantCoverage | None = None, *rows: dict[str, Any]) -> healthcheck.ScenarioCoverage:
    return healthcheck.ScenarioCoverage(rows=list(rows or (_A, _Z)), tenant=tenant or _edr())


def _ask(*, run: bool = True, repair: bool = True) -> dict[str, Any]:
    options: list[dict[str, Any]] = []
    if repair:
        options.append(
            {
                "key": "fix_reader_first",
                "label": "Repair the EDR reader first",
                "effect": "Nothing runs now. The reader is repaired first, then the steps are launched.",
            }
        )
    if run:
        options.append({"key": "launch", "label": "Run the approved steps", "effect": "Shows what the EDR does."})
    options.append({"key": "wait", "label": "Do not run", "effect": "Nothing runs now; the case stays open."})
    return {
        "question": "Launch the approved steps?",
        "context": "The case has one affected laptop.",
        "options": options,
        "recommendation": options[0]["key"],
    }


def _payload(*ids: str, source: str | None = None) -> dict[str, Any]:
    return {"approved_inject_ids": list(ids), **({"verdict_source": source} if source else {})}


def _apply(ask: dict[str, Any], payload: Any, coverage: Any) -> tuple[dict[str, Any], list[str]]:
    healthcheck.take_warnings()
    out = healthcheck.apply_errors(ask, _COLLECTOR, payload=payload, coverage=coverage)
    return out, healthcheck.take_warnings()


def _context(ask: dict[str, Any]) -> str:
    return str(ask.get("context_full") or ask["context"])


# ── The write warning ──


@pytest.mark.parametrize("source", [None, "edr_direct"])
@pytest.mark.parametrize("types", [None, []], ids=["types-not-returned", "types-declared"])
@pytest.mark.parametrize("ids", [["a"], ["a", "z"]], ids=["a", "a-z"])
def test_a_repair_the_launch_does_not_need_is_said_to_the_agent(
    ids: list[str], types: list[str] | None, source: str | None
) -> None:
    out, warnings = _apply(_ask(), _payload(*ids, source=source), _coverage(_edr(types=types)))
    assert warnings == [healthcheck.needless_repair_warning("fix_reader_first", recommended=True)]
    assert "can be scored now" in warnings[0]
    assert out["recommendation"] == "fix_reader_first"
    # The card says nothing against the run, and every option keeps the agent's words.
    assert out["options"] == _ask()["options"]
    assert card_leads.HEALTHCHECK_LEAD not in _context(out)


def test_an_option_not_recommended_is_named_without_the_recommendation() -> None:
    _, warnings = _apply({**_ask(), "recommendation": "launch"}, _payload("a"), _coverage())
    assert warnings == [healthcheck.needless_repair_warning("fix_reader_first", recommended=False)]


def test_a_card_whose_only_launch_waits_is_not_said_at_risk() -> None:
    out, warnings = _apply(_ask(run=False), _payload("a"), _coverage())
    assert len(warnings) == 1
    assert card_leads.HEALTHCHECK_LEAD not in _context(out) and card_leads.REPAIR_LEAD not in _context(out)


def test_no_repair_option_means_no_warning() -> None:
    assert _apply(_ask(repair=False), _payload("a"), _coverage())[1] == []


def test_a_card_completed_twice_warns_once() -> None:
    healthcheck.take_warnings()
    once = healthcheck.apply_errors(_ask(), _COLLECTOR, payload=_payload("a"), coverage=_coverage())
    twice = healthcheck.apply_errors(once, _COLLECTOR, payload=_payload("a"), coverage=_coverage())
    assert twice == once
    assert len(healthcheck.take_warnings()) == 1


@pytest.mark.parametrize(
    ("option", "waits"),
    [
        ({"label": "Repair the collector first", "effect": "Nothing runs until the collector is repaired."}, True),
        ({"label": "Wait", "effect": "Nothing runs now.", "requires_healthcheck_ok": True}, True),
        ({"label": "Do not run", "effect": "Nothing runs now; the check stays in error."}, False),
        ({"label": "Fix the payload, then run", "effect": "Nothing runs now."}, False),
        ({"label": "Run the steps", "effect": "Runs the steps; the collector is checked after."}, False),
    ],
)
def test_waits_for_collector(option: dict[str, Any], waits: bool) -> None:
    assert healthcheck.waits_for_collector(option) is waits


# ── Covered is not running ──


def _two_tools(edr: timedelta | None, siem: timedelta | None) -> cov.TenantCoverage:
    return cov.tenant_coverage(
        [_platform("EDR", "edr"), _platform("SIEM", "siem")],
        [_collector("edr", edr), _collector("siem", siem, ["LOGGING"])],
    )


@pytest.mark.parametrize(
    "tenant",
    [_edr(_STALE), _edr(None), _two_tools(_STALE, _FRESH)],
    ids=["stopped", "never-ran", "stopped-beside-another-that-runs"],
)
def test_a_stopped_collector_leaves_the_repair_to_the_agent(tenant: cov.TenantCoverage) -> None:
    out, warnings = _apply(_ask(), _payload("a"), _coverage(tenant))
    assert warnings == []
    assert out["recommendation"] == "fix_reader_first"


def test_another_collector_stopped_does_not_silence_the_warning() -> None:
    assert len(_apply(_ask(), _payload("a"), _coverage(_two_tools(_FRESH, _STALE), _A, _GAP))[1]) == 1


def test_a_vulnerability_scanner_says_nothing_about_an_unscoped_detection() -> None:
    row = _row("u", "Unscoped step", ("DETECTION", []))
    platforms = [_platform("EDR", "edr"), _platform("VULNERABILITY_SCANNER", "scan")]
    for edr, scan, expected in ((_FRESH, _STALE, 1), (_STALE, _FRESH, 0)):
        tenant = cov.tenant_coverage(platforms, [_collector("edr", edr), _collector("scan", scan)])
        assert len(_apply(_ask(), _payload("u"), _coverage(tenant, row, _Z))[1]) == expected


def test_an_unread_coverage_or_last_run_proves_nothing() -> None:
    assert _apply(_ask(), _payload("a"), None)[1] == []
    unread = cov.tenant_coverage([_platform("EDR", "edr")], [])
    assert _apply(_ask(), _payload("a"), _coverage(unread))[1] == []


def test_an_error_no_inject_explains_is_never_said_harmless() -> None:
    assert _apply(_ask(), _payload("a"), _coverage(_edr(), _A))[1] == []


def test_the_repair_judgement_reads_the_collector_the_uncovered_step_needs() -> None:
    # The SIEM collector is the one a repair would be for; the EDR one running says nothing about it.
    stopped = _coverage(_two_tools(_FRESH, _STALE), _A, _GAP)
    assert not healthcheck.repair_cannot_clear(_COLLECTOR, stopped, ["a", "g"])
    assert "The collector runs" not in healthcheck.healthcheck_line(_COLLECTOR, stopped, ["a", "g"])
    out, warnings = _apply(_ask(), _payload("a", "g"), stopped)
    assert card_leads.REPAIR_LEAD in _context(out)
    assert not any("cannot" in w or "scored now" in w for w in warnings)
    running = _coverage(_two_tools(_STALE, _FRESH), _A, _GAP)
    assert healthcheck.repair_cannot_clear(_COLLECTOR, running, ["a", "g"])


@pytest.mark.parametrize("source", [None, "edr_direct"])
def test_a_repair_that_cannot_clear_the_check_is_warned_whatever_the_verdict_source(source: str | None) -> None:
    coverage = _coverage(_two_tools(_FRESH, _FRESH), _A, _GAP)
    out, warnings = _apply(_ask(), _payload("a", "g", source=source), coverage)
    line = healthcheck.repair_line("fix_reader_first", _COLLECTOR, coverage, ["a", "g"])
    assert f"Your recommendation is kept. {line}" in warnings
    assert out["recommendation"] == "fix_reader_first"


# ── Logging is not scored ──


@pytest.mark.parametrize("types", [None, []], ids=["types-not-returned", "types-declared"])
def test_a_logging_gap_alone_marks_no_run_unscored(types: list[str] | None) -> None:
    for payload in (None, _payload("a", "z")):
        out, _ = _apply(_ask(repair=False), payload, _coverage(_edr(types=types)))
        assert card_leads.HEALTHCHECK_LEAD not in _context(out)
        assert all(healthcheck.UNSCORED_LEAD not in str(o["effect"]) for o in out["options"])
    # Their collector stopped: the check still leads a whole-scenario launch.
    out, _ = _apply(_ask(repair=False), None, _coverage(_edr(_STALE, types)))
    assert card_leads.HEALTHCHECK_LEAD in _context(out)


# ── The healthcheck answer ──


class _Resp:
    content = b"[]"

    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


async def _healthcheck(monkeypatch: pytest.MonkeyPatch, rows: Any, **answers: Any) -> tuple[str, list[str]]:
    reads: list[str] = []
    served = {
        "/api/scenarios/s1/healthchecks": [_ERROR_ROW],
        "/api/scenarios/s1/injects": rows,
        "/api/security_platforms": [_platform("EDR", "edr")],
        "/api/collectors": [_collector("edr", _FRESH)],
        **{path.replace("__", "/"): value for path, value in answers.items()},
    }

    async def fake(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> tuple[Any, Any]:
        reads.append(path)
        value = served[path]
        if isinstance(value, Exception):
            raise value
        return (None, value) if isinstance(value, str) else (_Resp(value), None)

    monkeypatch.setattr(simulations, "_api", fake)
    executor = CallableToolExecutor()
    build_tools("https://demo.openaev.io||t", executor)
    result = await executor.execute_tool(
        ToolCall(id="h", name="manage_openaev_scenario", arguments={"action": "healthcheck", "scenario_id": "s1"})
    )
    assert not result.is_error, result.content
    return result.content, reads


async def test_the_answer_names_logging_and_the_last_run(monkeypatch: pytest.MonkeyPatch) -> None:
    content, reads = await _healthcheck(monkeypatch, [_A, _Z])
    assert "most likely Logging on 1 inject: Log step (z)" in content
    assert "It calls for no repair." in content
    assert "edr collector (EDR) last ran 20" in content and "UTC, running" in content
    assert "Endpoint step" not in content
    assert len(reads) == len(set(reads)), "each read once"


async def test_the_answer_names_a_real_gap_and_the_registered_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    content, _ = await _healthcheck(monkeypatch, [_A, _GAP], __api__collectors=[_collector("edr", _STALE)])
    assert "- Detection: no collector answers it on 1 inject: SIEM step (g). It is not scored there." in content
    assert "Registered security platform types: EDR." in content
    assert "no recent run" in content and "Logging" not in content


async def test_a_large_scenario_keeps_the_answer_short(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row(f"i-{n}", f"Step {n} " + "x" * 300, ("DETECTION", ["SIEM"]), ("LOGGING", [])) for n in range(300)]
    content, _ = await _healthcheck(monkeypatch, rows)
    assert "300 injects:" in content and "and 295 more" in content
    assert len(content) < 2500


@pytest.mark.parametrize(
    "answers",
    [
        {"__api__security_platforms": "OpenAEV error (HTTP 403)"},
        {"__api__security_platforms": RuntimeError("boom")},
        {"__api__scenarios__s1__injects": "OpenAEV error (HTTP 500)"},
    ],
    ids=["refused", "raised", "injects"],
)
async def test_an_unread_reason_is_said_and_never_fails(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]
) -> None:
    content, _ = await _healthcheck(monkeypatch, [_A, _Z], **answers)
    assert "EMPTY" in content
    assert "not read" in content and "It does not say that a collector is down." in content


async def test_unread_collectors_are_said_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    content, _ = await _healthcheck(monkeypatch, [_A, _Z], __api__collectors="OpenAEV error (HTTP 403)")
    assert "last run not read" in content and "running" not in content


async def test_a_healthy_check_reads_no_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    content, reads = await _healthcheck(monkeypatch, [_A], __api__scenarios__s1__healthchecks=[])
    assert "/api/collectors" not in reads and "Why" not in content


# ── The seeded texts ──


def test_the_three_seeded_texts_carry_one_scoped_rule() -> None:
    personas = Path(ba.__file__).parent / "seed_data" / "agent_persona"
    texts = [ba.CTEM_RETEST_HEALTHCHECK_RULE, ba.CTEM_RETEST_GATE_BLOCK_RULE] + [
        (personas / f"{name}.md").read_text(encoding="utf-8")
        for name in ("ctem-threat-response-orchestrator", "ctem-vuln-prioritization-orchestrator")
    ]
    for text in texts:
        assert text.count(ba.CTEM_COLLECTOR_REPAIR_RULE) == 1
        assert "repairs the collector first" not in text
    assert "on the steps this launch plays" in ba.CTEM_COLLECTOR_REPAIR_RULE
