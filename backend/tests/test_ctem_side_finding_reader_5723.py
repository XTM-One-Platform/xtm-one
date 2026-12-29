# SPDX-License-Identifier: Apache-2.0
"""#5723: a side finding an agent records is read with a person's access, never the agent id's.

Before #5723 ``update_ctem_case(side_findings=...)`` recorded each signal with the agent id as
``recorded_by``. The scope gate read the CVE scores with the recorder's own OpenCTI and OpenCRQ
access, which no agent id has: every read failed, and under ``cvss_min`` with ``missing_score: hold``
every such signal went to the watchlist with ``score_missing`` (KEV read false). The signal is now
recorded for the person the tool acts for, the agent in ``recorded_by_agent_id``; a row an older build
recorded under its agent id is read like a ``system`` signal (evaluator, else the fallback reader), and
the boot pass decides the held ones again.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.cases import side_finding_record, signal_admission, signal_record
from app.services.ctem.repairs import scope_gate_backfill as backfill
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

NOW = datetime(2026, 12, 15, 23, 0, tzinfo=UTC)
TODAY = date(2026, 12, 15)
CVE = "CVE-2026-21762"
USER = uuid.uuid4()
AGENT = str(uuid.uuid4())
OWNER = uuid.uuid4()


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "software": [{"product": "nginx"}],
            "assets_exposure": [{"name": "shop.example.com", "internet_facing": "yes", "products": ["nginx"]}],
            "prioritization_policy": {"cvss_min": 7.0, "missing_score": "hold"},
        }
    )


def _cve() -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="manual",
        evidence={"software": "nginx"},
    )


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


def _db() -> Any:
    return SimpleNamespace(info={}, begin_nested=lambda: _Nested())


# -- the record --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_tool_side_finding_is_recorded_for_the_person_and_names_the_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []

    async def _record(_db: Any, **kw: Any) -> tuple[Any, bool]:
        seen.append(kw)
        return SimpleNamespace(id=uuid.uuid4()), True

    async def _gate(_db: Any, _row: Any, *, created: bool) -> Any:
        return None

    class _Db:
        def add(self, _row: Any) -> None:
            return None

        @asynccontextmanager
        async def begin_nested(self):  # type: ignore[no-untyped-def]
            yield self

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), trigger_path="new_vulnerability")
    (finding,) = side.parse(
        [{"subject": "pc-042", "subject_kind": "asset", "trigger_path": "new_exposure", "source": "defender"}]
    )
    event, why = await side_finding_record.record(
        _Db(), case, finding, actor=AGENT, now=NOW, recorded_via="tool", agent_id=AGENT, recorded_by=str(USER)
    )
    assert why is None
    (call,) = seen
    assert call["recorded_by"] == str(USER) and call["recorded_by_agent_id"] == AGENT
    # The history event keeps the agent as its actor.
    assert event.actor == AGENT
    # Without a person (a listener, the re-scope sweep) the actor records, as before.
    await side_finding_record.record(_Db(), case, finding, actor="system", now=NOW)
    assert seen[-1]["recorded_by"] == "system"


def test_the_case_tool_and_the_agent_close_pass_the_person() -> None:
    import inspect

    from app.services.builtin_tools import ctem_cases as tools
    from app.services.ctem.cases import cases_store as ctem_cases_store

    source = inspect.getsource(tools.build_ctem_case_tools)
    assert "recorded_by=str(scope)" in source and "recorded_for=str(scope)" in source
    guard = inspect.getsource(ctem_cases_store.update_case)
    assert "recorded_by=recorded_for" in guard


# -- the reader --------------------------------------------------------------------------------------


def test_a_row_its_agent_recorded_reads_with_the_evaluator_never_the_agent_id() -> None:
    legacy = SimpleNamespace(recorded_by=AGENT, recorded_by_agent_id=AGENT)
    assert store.recorded_by_its_agent(legacy)
    assert store.scenario_reader(legacy, OWNER) == OWNER  # type: ignore[arg-type]
    assert store.scenario_reader(legacy, None) is None  # type: ignore[arg-type]
    person = SimpleNamespace(recorded_by=str(USER), recorded_by_agent_id=AGENT)
    assert not store.recorded_by_its_agent(person)
    assert store.scenario_reader(person, OWNER) == USER  # type: ignore[arg-type]
    api = SimpleNamespace(recorded_by=str(USER), recorded_by_agent_id=None)
    assert store.scenario_reader(api, OWNER) == USER  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded_by", [AGENT, str(USER)], ids=["agent", "user"])
async def test_the_cve_score_is_read_and_decides_the_score_check(
    monkeypatch: pytest.MonkeyPatch, recorded_by: str
) -> None:
    readers: list[Any] = []

    async def _scores(_db: Any, reader: Any, cves: list[str], *, release: bool = False) -> tuple[Any, str]:
        readers.append(reader)
        if reader is None:
            return (None, None, False), "no reader"
        return (7.5, 0.31, True, "3"), gate.LOOKUP_READ

    async def _owner(_db: Any) -> uuid.UUID:
        return OWNER

    monkeypatch.setattr(ctem_cve_software, "cve_scores", _scores)
    monkeypatch.setattr(store, "default_scenario_reader", _owner)
    row = SimpleNamespace(id="s1", recorded_by=recorded_by, recorded_by_agent_id=AGENT)
    facts = await store._with_cve_scores(_db(), row, _cve(), _profile())  # type: ignore[arg-type]
    assert readers == [OWNER if recorded_by == AGENT else USER]
    assert facts.score_lookup == gate.LOOKUP_READ and facts.cve_cvss == 7.5 and facts.cve_kev is True
    decision = gate.decide(_profile(), replace(facts, cve_kev=False), today=TODAY)
    assert decision.record["reason_code"] != store.SCORE_MISSING_CODE
    check = next(c for c in decision.record["policy_checks"] if c["rule"] == "cvss_min")
    assert check["value"] == 7.5 and check["source"] == "opencti" and check["passed"] is True
    assert decision.record["reconcile"]["score_lookup"] == gate.LOOKUP_READ


# -- the heal ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_recheck_decides_again_a_held_row_its_agent_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    held = SimpleNamespace(
        id=uuid.uuid4(),
        recorded_by=AGENT,
        recorded_by_agent_id=AGENT,
        state="watchlist",
        decision={"reason_code": store.SCORE_MISSING_CODE},
    )
    decided: list[Any] = []

    class _Db:
        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalars=lambda: [held])

    async def _prepare(_db: Any, rows: list[Any], **_kw: Any) -> None:
        return None

    async def _again(_db: Any, rows: list[Any], **_kw: Any) -> dict[str, int]:
        decided.extend(rows)
        return {"case": len(rows)}

    monkeypatch.setattr(store, "prepare_cve_reads", _prepare)
    monkeypatch.setattr(store, "_decide_again", _again)
    counts = await store.recheck_score_missing(_Db(), organization_id=uuid.uuid4(), since=NOW)  # type: ignore[arg-type]
    assert decided == [held] and counts == {"case": 1}


def test_the_boot_pass_runs_again_for_5723() -> None:
    # #5986 bumped the version again: the boot pass still runs after 5723.
    assert backfill.UPGRADE_REPAIR_VERSION not in ("4876", "4644")
    assert backfill.UPGRADE_MARKER_KEY.endswith(f":{backfill.UPGRADE_REPAIR_VERSION}")
