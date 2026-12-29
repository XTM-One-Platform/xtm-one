# SPDX-License-Identifier: Apache-2.0

"""#2829: the scope gate reads the fixed version OpenCTI holds on a CVE before any case exists.

The OpenCTI vulnerability listener writes no ``fixed_version``, so every CVE matched by a
versionless reference (``7-Zip``, ``Firefox``) stayed ``version_not_verified`` and the
vulnerability path opened no case. The store now reads the Software that ``remediates``
the CVE (else a Course of Action naming a version) and the gate checks the running
version on it; with no fix known anywhere the signal stays held as before (#2747).
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

TODAY = date(2026, 11, 28)
WORKSTATIONS = "Employee workstations"
SEVEN_ZIP = "7-Zip 23.01 (x64)"


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": WORKSTATIONS, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium", "kev_always_in": True},
        }
    )


def _device(name: str, label: str, *versions: str) -> pa.Reacher:
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={label.lower(): label, "windows": "Windows"},
        os_family="Windows",
        versioned={label},
        versions={label: set(versions)},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", name))
    return reacher


def _index(*reachers: pa.Reacher) -> pa.PrimaryAssetIndex:
    return pa.PrimaryAssetIndex(loaded=True, reachers=list(reachers))


def _cve(**kw: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2024-11477",
        source_provider="opencti",
        evidence={"software": ["7-Zip"], "cve": "CVE-2024-11477", "kev": True, "cvss": 7.8},
        cve_kev=True,
        **kw,
    )


def test_a_remediates_fix_verifies_a_running_version_below_it() -> None:
    facts = _cve(cve_fixes=("24.09",), cve_fix_source=gate.FIX_SOURCE_REMEDIATES, fix_lookup="read")
    decision = gate.decide(_profile(), facts, primary_assets=_index(_device("WS-01", SEVEN_ZIP, "23.01")), today=TODAY)
    reconcile = decision.record["reconcile"]
    assert decision.record["reason_code"] != "version_not_verified"
    assert [h["version_verified"] for h in reconcile["primary_assets"]] == [True]
    assert reconcile["fixed_versions"] == ["24.09"]
    assert reconcile["fixed_version_source"] == "opencti_remediates"
    assert reconcile["fix_lookup"] == "read"
    assert decision.outcome == "case"


def test_the_same_asset_on_the_fixed_version_is_not_verified() -> None:
    facts = _cve(cve_fixes=("24.09",), cve_fix_source=gate.FIX_SOURCE_REMEDIATES, fix_lookup="read")
    decision = gate.decide(_profile(), facts, primary_assets=_index(_device("WS-02", SEVEN_ZIP, "24.09")), today=TODAY)
    assert decision.outcome != "case"
    assert all(h["version_verified"] is False for h in decision.record["reconcile"]["primary_assets"])


def test_a_course_of_action_fix_is_read_the_same_way() -> None:
    facts = _cve(cve_fixes=("24.09",), cve_fix_source=gate.FIX_SOURCE_COURSE_OF_ACTION, fix_lookup="read")
    decision = gate.decide(_profile(), facts, primary_assets=_index(_device("WS-01", SEVEN_ZIP, "23.01")), today=TODAY)
    assert decision.record["reconcile"]["fixed_version_source"] == "course_of_action"
    assert decision.outcome == "case"


def test_a_kev_cve_with_no_fix_anywhere_stays_version_not_verified() -> None:
    decision = gate.decide(
        _profile(),
        _cve(fix_lookup="read"),
        primary_assets=_index(_device("WS-01", SEVEN_ZIP, "23.01")),
        today=TODAY,
    )
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reconcile"]["fixed_version_source"] == "none"
    assert decision.record["reconcile"]["proven"] is False
    assert decision.record["incomplete"] is False


def test_a_failed_fix_read_leaves_the_held_decision_incomplete_for_the_retry() -> None:
    decision = gate.decide(
        _profile(),
        _cve(fix_lookup=ctem_cve_software.LOOKUP_FAILED),
        primary_assets=_index(_device("WS-01", SEVEN_ZIP, "23.01")),
        today=TODAY,
    )
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["incomplete"] is True


def test_the_evidence_fix_wins_over_the_opencti_read() -> None:
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2024-11477",
        evidence={"software": ["7-Zip"], "fixed_version": "22.00"},
        cve_fixes=("24.09",),
        cve_fix_source=gate.FIX_SOURCE_REMEDIATES,
    )
    assert gate.signal_fixes(facts) == (["22.00"], "evidence")
    assert gate.signal_fixes(_cve()) == ([], "none")
    # A read with no source named is never trusted as a fix.
    assert gate.signal_fixes(_cve(cve_fixes=("24.09",))) == ([], "none")


def test_several_remediating_branches_keep_the_per_branch_semantics() -> None:
    facts = _cve(cve_fixes=("23.02", "24.09"), cve_fix_source=gate.FIX_SOURCE_REMEDIATES, fix_lookup="read")
    hits = _index(_device("WS-03", SEVEN_ZIP, "23.01")).reach(["7-Zip"], fixed_version=gate.signal_fixes(facts)[0])
    assert [h["version_verified"] for h in hits] == [True]
    above = _index(_device("WS-04", SEVEN_ZIP, "23.05")).reach(["7-Zip"], fixed_version=gate.signal_fixes(facts)[0])
    assert [h["version_verified"] for h in above] == [False]


def test_remediating_versions_and_course_of_action_versions_are_parsed() -> None:
    relations: list[dict[str, Any]] = [
        {"from": {"name": "7-Zip", "version": "24.09"}},
        {"from": {"name": "7-Zip", "version": "24.09"}},
        {"from": {"name": "7-Zip", "version": ""}},
        {"from": {}},
        {},
    ]
    assert cve_reads.remediating_versions(relations) == ["24.09"]
    courses = [{"from": {"name": "Upgrade 7-Zip to 24.09"}}, {"from": {"name": "Disable the feature"}}]
    assert cve_reads.course_of_action_versions(courses) == ["24.09"]


@pytest.mark.asyncio
async def test_read_cve_fixes_reads_remediates_then_courses_of_action(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def fake_graphql(client: Any, base_url: str, headers: Any, query: str, variables: Any = None) -> Any:
        calls.append(query)
        if "vulnerabilities" in query:
            return {"vulnerabilities": {"edges": [{"node": {"id": "v1", "name": "CVE-2024-11477"}}]}}, None
        if "CtemGateCveFixSoftware" in query or "CtemGateCveRanges" in query:
            assert variables["to"] == ["v1"]
            return {"stixCoreRelationships": {"edges": []}}, None
        return {"stixCoreRelationships": {"edges": [{"node": {"from": {"name": "Update 7-Zip to 24.09"}}}]}}, None

    monkeypatch.setattr("app.integrations.providers.opencti._common._graphql", fake_graphql)
    client: Any = None
    found = await cve_reads.read_cve_fixes(client, "https://octi", {}, ["CVE-2024-11477"])
    # The vulnerability, its fixes, its affected ranges (#6750), then the courses of action.
    assert found == (("24.09",), "course_of_action") and len(calls) == 4


@pytest.mark.asyncio
async def test_read_cve_fixes_answers_none_when_opencti_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_graphql(client: Any, base_url: str, headers: Any, query: str, variables: Any = None) -> Any:
        return {}, "boom"

    monkeypatch.setattr("app.integrations.providers.opencti._common._graphql", fake_graphql)
    client: Any = None
    assert await cve_reads.read_cve_fixes(client, "https://octi", {}, ["CVE-2024-11477"]) is None


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_the_store_reads_the_fix_only_for_a_held_versionless_match(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[Any, ...]] = []

    async def fake_cve_fixes(
        db: Any, reader: Any, cves: list[str], *, release: bool = False
    ) -> tuple[tuple[tuple[str, ...], str], str]:
        seen.append((reader, tuple(cves), release))
        return (("24.09",), "opencti_remediates"), "read"

    async def no_fallback(db: Any) -> None:
        return None

    monkeypatch.setattr(ctem_cve_software, "cve_fixes", fake_cve_fixes)
    monkeypatch.setattr(store, "default_scenario_reader", no_fallback)
    db: Any = SimpleNamespace(info={}, begin_nested=lambda: _Nested())
    recorder = uuid.uuid4()
    row: Any = SimpleNamespace(id="s1", recorded_by=str(recorder))
    index = _index(_device("WS-01", SEVEN_ZIP, "23.01"))

    facts = await store._with_cve_fixes(db, row, _cve(), _profile(), index)
    assert facts.cve_fixes == ("24.09",)
    assert facts.cve_fix_source == "opencti_remediates" and facts.fix_lookup == "read"
    assert seen == [(recorder, ("CVE-2024-11477",), False)]
    decision = gate.decide(_profile(), facts, primary_assets=index, today=TODAY)
    assert decision.outcome == "case"

    # The evidence already names a fix: no read.
    with_fix = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2024-11477",
        evidence={"software": ["7-Zip"], "fixed_version": "24.09"},
    )
    assert await store._with_cve_fixes(db, row, with_fix, _profile(), index) is with_fix
    # Not a version-checked path: no read.
    threat = gate.SignalFacts(
        trigger_path="new_threat", lens="world", subject_kind="threat", subject_ref="CVE-2024-11477"
    )
    assert await store._with_cve_fixes(db, row, threat, _profile(), index) is threat
    assert len(seen) == 1
    # A bulk pass decides from the session cache, never reading again.
    cached = await store._with_cve_fixes(db, row, _cve(), _profile(), index, remote=False)
    assert cached.cve_fixes == ("24.09",) and len(seen) == 1


@pytest.mark.asyncio
async def test_a_failed_store_read_is_recorded_never_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(db: Any, reader: Any, cves: list[str], *, release: bool = False) -> Any:
        raise RuntimeError("down")

    async def no_fallback(db: Any) -> None:
        return None

    monkeypatch.setattr(ctem_cve_software, "cve_fixes", boom)
    monkeypatch.setattr(store, "default_scenario_reader", no_fallback)
    db: Any = SimpleNamespace(info={}, begin_nested=lambda: _Nested())
    row: Any = SimpleNamespace(id="s1", recorded_by=str(uuid.uuid4()))
    facts = await store._with_cve_fixes(db, row, _cve(), _profile(), _index(_device("WS-01", SEVEN_ZIP, "23.01")))
    assert facts.cve_fixes == () and facts.fix_lookup == ctem_cve_software.LOOKUP_FAILED
